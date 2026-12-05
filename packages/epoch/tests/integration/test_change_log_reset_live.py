"""Integration test: on a real server, a full epoch change log still takes a reset, which frees its table's records.

Design: reports ``.prawduct/artifacts/design-change-log-stays-under-its-bound.md`` sections 3.2-3.3. The server stores
a rollup first and purges after, so a log at its bound would refuse the reset too; the source's reserve keeps room
for it. Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.exceptions import GenerationUnavailableError
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochChangeRetention, EpochGenerationSource
from threetears.nats import NatsClient, set_default_namespace

pytestmark = pytest.mark.integration

_TABLE = "group_members"
_OTHER = "role_assignments"


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[NatsClient]:
    namespace = f"reset{uuid.uuid4().hex[:6]}"
    set_default_namespace(namespace)
    async with await NatsClient.connect(nats_url=url, nats_subject_namespace=namespace, client_name="reset") as nc:
        yield nc


async def test_a_full_log_takes_a_reset_which_frees_its_tables_records(nats_container: str) -> None:
    async with _client(nats_container) as nc:
        source = EpochGenerationSource(nc, change_retention=EpochChangeRetention(max_bytes=64 * 1024))
        await source.advance_with_change(_OTHER, [ChangedRow(ids=["kept"])])
        await source.raise_bound(rollups=True)
        change_log = nc.change_log(EPOCH_CHANGES_BUCKET)
        with pytest.raises(GenerationUnavailableError):
            for index in range(10_000):
                await source.advance_with_change(_TABLE, [ChangedRow(ids=[f"row-{index:05d}" * 4])])
        full = await change_log.state()
        assert full is not None and full.max_bytes == 64 * 1024

        token = await source.advance_with_change(_TABLE, None, reason="reset")

        after = await change_log.state()
        assert after is not None and after.bytes < full.bytes // 4
        reset_seq = int(token.rpartition(":")[2])
        held = await change_log.records_after(f"_all.{_TABLE}.e", 0, reset_seq)
        assert [entry.seq for entry in held] == [reset_seq]
        assert len(await change_log.records_after(f"_all.{_OTHER}.e", 0, reset_seq)) == 1
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["after-the-reset"])])
