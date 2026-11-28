"""Integration: writer lanes on a real PostgreSQL / YugabyteDB scope epochs table (``ScopeEpochs``' "Lanes").

What the unit tests (``test_scope_epoch_lanes.py``, DuckDB with the row locks judged by key) cannot prove: that the
database's own row locks never make one lane wait on the other. Every connection here sets a short ``lock_timeout``,
so a statement that would wait on the other lane's lock fails within it instead of passing late:

- one lane's ``begin``, ``touch`` and ``commit`` run while the other lane's data transaction is open;
- a lane's ``begin`` behind its own open data transaction is refused at once (``EpochRecordBusyError``);
- each lane's commit moves only its own scopes, a scope both touch stays pending until both commit, and commit epochs
  strictly increase whatever order the lanes commit in;
- a lane whose lease is free is abandoned alone;
- the migration: a table made before ``issued`` (the old declaration) refuses a lane with how to fix it, serves the
  default lane, and takes lanes once the column is added.

Uses the session-scoped ``db_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import asyncpg
import pytest
from sqlalchemy import MetaData

from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.scope_epochs import (
    EpochRecordBusyError,
    LanesNeedIssuedError,
    ScopeEpochs,
    WriterLease,
    scope_epochs_collection,
    scope_epochs_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.testing.plans import on_yugabyte

pytestmark = pytest.mark.integration

_TABLE = "scope_epochs"
AP = "ap"
LSF = "lsf"

#: how long any statement here may wait on a row lock: a lane waiting on the other fails within it
_LOCK_TIMEOUT = "2s"


@dataclass
class _Held:
    pool: asyncpg.Pool
    schema: str


async def _pool(db_container: str, *, issued: bool = True) -> _Held:
    schema = f"lanes_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(db_container)
    try:
        await admin.execute(f"CREATE SCHEMA {schema}")
    finally:
        await admin.close()
    pool = await asyncpg.create_pool(
        db_container,
        min_size=1,
        max_size=6,
        server_settings={"search_path": schema, "lock_timeout": _LOCK_TIMEOUT},
    )
    assert pool is not None
    async with pool.acquire() as conn:
        yugabyte = await on_yugabyte(conn)
        for statement in scope_epochs_schema(_TABLE).create_statements(yugabyte=yugabyte):
            await conn.execute(statement)
        if not issued:
            # the table as declared before the lanes: the migration's down side
            await conn.execute(f"ALTER TABLE {_TABLE} DROP COLUMN issued")
    return _Held(pool, schema)


def _epochs(pool: asyncpg.Pool, *, lanes: tuple[str, ...] = (AP, LSF), **kwargs: Any) -> ScopeEpochs:
    registry = CollectionRegistry()
    l1 = SQLiteBackend(db_name=f"lanes_{uuid.uuid4().hex[:8]}")
    collection_class = scope_epochs_collection(_TABLE)
    metadata = MetaData()
    collection_class.schema.to_sqlalchemy_table(metadata)
    l1.initialize(metadata)
    registry.configure(l1_backend=l1, l3_pool=SqlL3Backend(pool), kv_key_scope="lanes-pod")
    return ScopeEpochs(collection_class(registry, DefaultCoreConfig(), None), lanes=lanes, **kwargs)


@pytest.fixture
async def held(db_container: str) -> AsyncIterator[_Held]:
    found = await _pool(db_container)
    try:
        yield found
    finally:
        await found.pool.close()


async def _begin(pool: asyncpg.Pool, epochs: ScopeEpochs, lane: str | None) -> int:
    async with pool.acquire() as conn, CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane)
    raise AssertionError("unreachable")


async def _touch(pool: asyncpg.Pool, epochs: ScopeEpochs, version: int, scopes: list[str], lane: str | None) -> None:
    async with pool.acquire() as conn, CallerTransaction(conn):
        await epochs.touch(version, scopes, conn=conn, lane=lane)


async def _commit(pool: asyncpg.Pool, epochs: ScopeEpochs, version: int, lane: str | None) -> int:
    async with pool.acquire() as conn, CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane)
    raise AssertionError("unreachable")


async def test_a_lane_never_waits_on_the_other_lane_s_open_data_transaction(held: _Held) -> None:
    epochs = _epochs(held.pool)
    lsf = await _begin(held.pool, epochs, LSF)
    async with held.pool.acquire() as open_conn, CallerTransaction(open_conn):
        await epochs.touch(lsf, ["lsf:state:TX"], conn=open_conn, lane=LSF)
        # the LSF data transaction stays open: every AP statement below would time out on a lock it held
        ap = await _begin(held.pool, epochs, AP)
        await _touch(held.pool, epochs, ap, ["state:TX"], AP)
        committed = await _commit(held.pool, epochs, ap, AP)
        assert (await epochs.snapshot()).epoch("state:TX") == committed
        with pytest.raises(EpochRecordBusyError):
            await _begin(held.pool, epochs, LSF)
    assert await _commit(held.pool, epochs, lsf, LSF) > committed


async def test_each_lane_moves_its_own_scopes_and_a_shared_scope_waits_for_both(held: _Held) -> None:
    epochs = _epochs(held.pool)
    ap = await _begin(held.pool, epochs, AP)
    lsf = await _begin(held.pool, epochs, LSF)
    await _touch(held.pool, epochs, ap, ["state:VA", "shared"], AP)
    await _touch(held.pool, epochs, lsf, ["lsf:state:VA", "shared"], LSF)
    first = await _commit(held.pool, epochs, ap, AP)
    middle = await epochs.settled()
    assert isinstance(middle, Unsettled) and middle.pending == {"lsf:state:VA", "shared"}
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("state:VA") == first and snapshot.epoch("lsf:state:VA") == 0
    second = await _commit(held.pool, epochs, lsf, LSF)
    snapshot = await epochs.snapshot()
    assert first < second == snapshot.version == snapshot.epoch("shared") == snapshot.epoch("lsf:state:VA")
    assert snapshot.pending == frozenset() and snapshot.writing is None


async def test_commit_epochs_strictly_increase_whatever_order_the_lanes_commit_in(held: _Held) -> None:
    epochs = _epochs(held.pool)
    committed: list[int] = []
    for order in ((AP, LSF), (LSF, AP)):
        versions = {AP: await _begin(held.pool, epochs, AP), LSF: await _begin(held.pool, epochs, LSF)}
        for lane in (AP, LSF):
            await _touch(held.pool, epochs, versions[lane], ["state:VA"], lane)
        for lane in order:
            committed.append(await _commit(held.pool, epochs, versions[lane], lane))
    assert committed == sorted(set(committed))


class _Lease:
    def __init__(self, held_keys: set[str]) -> None:
        self.held_keys = held_keys

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


async def test_a_lane_whose_lease_is_free_is_abandoned_alone(held: _Held) -> None:
    lease = _Lease({"ap"})
    writers = {AP: WriterLease(lease, "ap"), LSF: WriterLease(lease, "lsf")}  # type: ignore[arg-type]
    epochs = _epochs(held.pool, writers=writers)
    ap = await _begin(held.pool, epochs, AP)
    lsf = await _begin(held.pool, epochs, LSF)
    await _touch(held.pool, epochs, ap, ["state:VA"], AP)
    await _touch(held.pool, epochs, lsf, ["lsf:state:VA"], LSF)
    settled = await _epochs(held.pool, lanes=(), writers=writers).settled()
    assert isinstance(settled, Unsettled) and settled.pending == {"state:VA"}
    assert await _commit(held.pool, epochs, ap, AP) > lsf


async def test_the_migration_old_table_serves_the_default_lane_and_takes_lanes_once_issued_is_added(
    db_container: str,
) -> None:
    found = await _pool(db_container, issued=False)
    try:
        plain = _epochs(found.pool, lanes=())
        version = await _begin(found.pool, plain, None)
        await _touch(found.pool, plain, version, ["state:VA"], None)
        assert await _commit(found.pool, plain, version, None) == version
        with pytest.raises(LanesNeedIssuedError, match="issued"):
            await _begin(found.pool, _epochs(found.pool), AP)
        await found.pool.execute(f"ALTER TABLE {_TABLE} ADD COLUMN IF NOT EXISTS issued BIGINT")
        epochs = _epochs(found.pool)
        ap = await _begin(found.pool, epochs, AP)
        await _touch(found.pool, epochs, ap, ["state:VA"], AP)
        assert await _commit(found.pool, epochs, ap, AP) > version
    finally:
        await found.pool.close()
