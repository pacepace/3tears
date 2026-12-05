"""Integration test: on a real server, the change log's anchor is its first record and a reset's rollup never moves
the log's first sequence past a follower carried to its start.

Design: reports ``.prawduct/artifacts/design-change-log-stays-under-its-bound.md`` 3.4, and the owner's ruling of
2026-12-05 (option 1): the declaration creates the stream open only to the anchor's subject, appends the anchor, then
opens it to every key, so no writer waiting for the log can land first. The keeper's L3 is the restore tests' stand-in
pool (its marks and catalog); the log is a real JetStream stream at a small bound. Uses the session-scoped
``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from nats.js.errors import APIError
from nats.js.manager import JetStreamManager

from threetears.core.collections.epoch_change import ChangedRow, epoch_change_body
from threetears.core.collections.log_keeper import LogKeeper
from threetears.core.exceptions import GenerationUnavailableError
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochChangeRetention, EpochGenerationReader, EpochGenerationSource
from threetears.nats import KvBucketNotFoundError, NatsClient, set_default_namespace

from packages.core.tests.unit.collections.restore_pool import RING, RestorePool

pytestmark = pytest.mark.integration

_ANCHOR_KEY = "_all.threetears_log_anchor.e"
_TABLE = "group_members"
_RETENTION = EpochChangeRetention(max_bytes=256 * 1024)


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"anchor{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="anchor") as nc:
        yield nc


def _keeper(source: EpochGenerationSource, lost: str = "none") -> tuple[LogKeeper, RestorePool]:
    pool = RestorePool(lost, datetime.now(UTC), [])
    return LogKeeper(pool, schema=RING, log=source), pool


async def test_the_declared_log_s_anchor_is_first_and_a_reset_never_strands_a_follower_from_its_start(
    nats_container: str,
) -> None:
    """Flips if the keeper's log does not hold its anchor first, rollups are not on after the anchor, or a reset of the
    table holding the log's oldest other records moves the first sequence past a follower whose mark is the log's start
    (it would be walked ``aged_out``, a false recovery)."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=_RETENTION, restored_from_l3=True)
        keeper, _pool = _keeper(source)
        started = (await keeper.run_pass()).started
        assert started is not None
        await keeper.run_pass()  # the anchor is in: the bound is raised and rollups turned on
        change_log = nc.change_log(EPOCH_CHANGES_BUCKET)
        first = await change_log.at(1)
        assert first is not None and first.key == _ANCHOR_KEY, first
        info = await nc.jetstream_context().stream_info(f"KV_{change_log.bucket}")
        assert info.config.allow_rollup_hdrs and info.config.subjects == [f"$KV.{change_log.bucket}.>"], info.config

        start_mark = f"{started}:0"  # a follower carried to the log's start
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["a"])])
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["b"])])
        reset = await source.advance_with_change(_TABLE, None, reason="reset")

        state = await change_log.state()
        assert state is not None and state.first_seq == 1, state
        held = await change_log.records_after(f"_all.{_TABLE}.e", 0, state.last_seq)
        assert [f"{started}:{entry.seq}" for entry in held] == [reset], "the reset rolled up its table's records"
        reader = EpochGenerationReader(nc)
        walk = await reader.changes_after("quiet_rows", start_mark, start_mark)
        assert walk.complete, walk
        assert not (await reader.quiet_after("quiet_rows", start_mark)).aged_out


async def test_a_writer_racing_the_restore_cannot_land_before_the_anchor(nats_container: str) -> None:
    """Flips if a writer waiting for a lost log's restore can append before the restored log's anchor (on 532ef9185 the
    log was open to every key from its creation, and the keeper appended its anchor a few round trips later)."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=_RETENTION, restored_from_l3=True)
        keeper, _pool = _keeper(source)
        lost = (await keeper.run_pass()).started
        assert lost is not None
        change_log = nc.change_log(EPOCH_CHANGES_BUCKET)
        await nc.jetstream_context().delete_stream(f"KV_{change_log.bucket}")
        writer_log = nc.change_log(EPOCH_CHANGES_BUCKET)
        landed: list[int] = []
        record = epoch_change_body(_TABLE, [ChangedRow(ids=["race"])])

        async def racing_writer() -> None:
            # a writer's append, tried back to back from before the restore declares the log until one lands
            for attempt in range(100_000):
                try:
                    landed.append(await writer_log.append(f"_all.{_TABLE}.e", record, msg_id=f"race-{attempt}"))
                    return
                except KvBucketNotFoundError:
                    await asyncio.sleep(0)

        writer = asyncio.create_task(racing_writer())
        await asyncio.sleep(0.05)
        done = await keeper.run_pass()
        await asyncio.wait_for(writer, timeout=30)

        assert done.restored is not None, done
        first = await change_log.at(1)
        assert first is not None and first.key == _ANCHOR_KEY, first
        assert landed and landed[0] > 1, landed


async def test_inside_the_narrow_window_a_write_is_not_appended_and_the_next_pass_opens_the_log(
    nats_container: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins what the narrow window does when the opening fails after the anchor is in: the log holds its anchor, a
    writer's epoch is not appended (refused as absent: the source raises, so its write's epoch is held by the ledger,
    never published missing), a follower reads the table as having no epoch yet (true: none can be in the log) and a
    watch started in the window hears the first record after the opening, and the keeper's next pass opens the log."""
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=_RETENTION, restored_from_l3=True)
        keeper, _pool = _keeper(source)
        opened = JetStreamManager.update_stream

        async def refused(self: JetStreamManager, config: object = None, **params: object) -> object:
            raise APIError(code=503, description="the opening refused for the test")

        monkeypatch.setattr(JetStreamManager, "update_stream", refused)
        with pytest.raises(GenerationUnavailableError):
            await keeper.run_pass()
        change_log = nc.change_log(EPOCH_CHANGES_BUCKET)
        state = await change_log.state()
        assert state is not None and state.last_seq == 1, state
        first = await change_log.at(1)
        assert first is not None and first.key == _ANCHOR_KEY, first

        with pytest.raises(GenerationUnavailableError):
            await source.advance_with_change(_TABLE, [ChangedRow(ids=["held"])])
        reader = EpochGenerationReader(nc)
        mark = f"{state.incarnation}:1"
        # the table's generation reads as the log's empty one: no record of it can be in a log open only to its anchor
        assert await reader.read(_TABLE) == f"{state.incarnation}:0"
        assert (await reader.changes_after(_TABLE, mark, mark)).complete

        async def first_heard() -> str | None:
            async for token in reader.watch(_TABLE):
                if token is not None:
                    return token
            return None

        watching = asyncio.create_task(first_heard())
        await asyncio.sleep(0.2)

        monkeypatch.setattr(JetStreamManager, "update_stream", opened)
        done = await keeper.run_pass()
        assert done.adopted == state.incarnation, done
        token = await source.advance_with_change(_TABLE, [ChangedRow(ids=["after"])])
        last = int(token.rpartition(":")[2])
        held = await change_log.records_after(f"_all.{_TABLE}.e", 0, last)
        assert [entry.seq for entry in held] == [last], "the window's write was never appended; the later one is"
        walk = await reader.changes_after(_TABLE, mark, token)
        assert walk.complete and len(walk.changes) == 1, walk
        assert await asyncio.wait_for(watching, timeout=10) == token, "the watch from the window hears it"
        assert (await nc.jetstream_context().stream_info(f"KV_{change_log.bucket}")).config.subjects == [
            f"$KV.{change_log.bucket}.>"
        ]
