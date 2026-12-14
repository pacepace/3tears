"""Integration: a bulk load under a writer lane on a real PostgreSQL / YugabyteDB scope epochs table.

What the unit tests (``test_scope_epoch_lane_loads.py``, DuckDB) cannot prove: that the lane touch statement
(``ddl.row_epoch.touch_lane_marks``: an ``INSERT ... SELECT unnest(...) ON CONFLICT`` on the marks) runs on the real
database, in the store's own transaction before the rows, and never waits on the other lane's open data transaction:

- a load under the LSF lane of a scope that exists and one that has none is moved, both, by the LSF commit, nothing left
  pending, and its stamp folds into ``*``'s ``last_epoch``;
- the load and the LSF commit run while the AP lane's data transaction is open (every connection sets a short
  ``lock_timeout``, so a wait fails within it);
- a default-lane load raises the scopes' own ``last_epoch`` as before and leaves no lane mark.

Uses the session-scoped ``db_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]
import pytest
from sqlalchemy import MetaData

from threetears.core.backends.protocol import LoadFile
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import (
    WHOLE,
    ScopeEpochs,
    scope_epochs_collection,
    scope_epochs_schema,
)
from threetears.core.config import DefaultCoreConfig
from threetears.core.ddl.row_epoch import EPOCH_COLUMN, next_epoch, row_versions
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.core.testing.plans import on_yugabyte

pytestmark = pytest.mark.integration

_TABLE = "scope_epochs"
_RESULTS = "lane_load_results"
_SCOPE = "state_code"
AP = "ap"
LSF = "lsf"

#: how long any statement here may wait on a row lock: a lane waiting on the other fails within it
_LOCK_TIMEOUT = "2s"

#: an LSF-shaped versioned table whose scopes are the epochs table's ``lsf:state:<code>``
_SCHEMA = TableSchema(
    name=_RESULTS,
    primary_key=(_SCOPE, "geo"),
    columns=[Column(_SCOPE, STRING_TYPE), Column("geo", STRING_TYPE), Column("votes", BIGINT_TYPE)],
    tenancy=TENANT_BY_SCHEMA,
    row_epoch=row_versions(_SCOPE, epochs=_TABLE, scope_prefix="lsf:state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table"),
)


@dataclass
class _Held:
    pool: asyncpg.Pool
    schema: str


@pytest.fixture
async def held(db_container: str) -> AsyncIterator[_Held]:
    schema = f"laneload_{uuid.uuid4().hex[:8]}"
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
        for statement in _SCHEMA.create_statements(yugabyte=yugabyte):
            await conn.execute(statement)
    try:
        yield _Held(pool, schema)
    finally:
        await pool.close()


def _epochs(pool: asyncpg.Pool) -> ScopeEpochs:
    registry = CollectionRegistry()
    l1 = SQLiteBackend(db_name=f"laneload_{uuid.uuid4().hex[:8]}")
    collection_class = scope_epochs_collection(_TABLE)
    metadata = MetaData()
    collection_class.schema.to_sqlalchemy_table(metadata)
    l1.initialize(metadata)
    registry.configure(l1_backend=l1, l3_pool=SqlL3Backend(pool), kv_key_scope="laneload-pod")
    return ScopeEpochs(collection_class(registry, DefaultCoreConfig(), None), lanes=(AP, LSF))


def _file(tmp_path: Path, states: list[str], name: str) -> LoadFile:
    rows = [{_SCOPE: state, "geo": f"{name}-g{index}", "votes": index} for index, state in enumerate(states)]
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    path = tmp_path / f"{name}.parquet"
    path.write_bytes(sink.getvalue())
    return LoadFile(url=path.as_uri(), rows=len(rows))


async def _load(
    pool: asyncpg.Pool, file: LoadFile, stamp: int, *, lane: str | None = None, version: int | None = None
) -> None:
    store = SqlL3Backend(pool)
    store.register_schema(_RESULTS, _SCHEMA)
    laned: dict[str, Any] = {"lane": lane, "write_version": version} if lane is not None else {}
    await store.load_files(
        _RESULTS,
        [file],
        columns=[_SCOPE, "geo", "votes"],
        constants={EPOCH_COLUMN: stamp},
        rows_per_transaction=2,
        timeout_ms=10_000,
        **laned,
    )


async def _begin(pool: asyncpg.Pool, epochs: ScopeEpochs, lane: str | None) -> int:
    async with pool.acquire() as conn, CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane)
    raise AssertionError("unreachable")


async def _commit(pool: asyncpg.Pool, epochs: ScopeEpochs, version: int, lane: str | None) -> int:
    async with pool.acquire() as conn, CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane)
    raise AssertionError("unreachable")


async def _row(pool: asyncpg.Pool, scope: str) -> asyncpg.Record | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow(f"SELECT * FROM {_TABLE} WHERE scope = $1", scope)  # noqa: S608 - a test's own table


async def test_a_lane_s_load_of_a_new_and_an_existing_scope_is_moved_by_its_commit_beside_the_other_lane(
    held: _Held, tmp_path: Path
) -> None:
    epochs = _epochs(held.pool)
    earlier = await _begin(held.pool, epochs, LSF)
    async with held.pool.acquire() as conn, CallerTransaction(conn):
        await epochs.touch(earlier, ["lsf:state:TX"], conn=conn, lane=LSF)
    await _commit(held.pool, epochs, earlier, LSF)
    assert await _row(held.pool, "lsf:state:AZ") is None

    lsf = await _begin(held.pool, epochs, LSF)
    ap = await _begin(held.pool, epochs, AP)
    stamp = next_epoch()
    async with held.pool.acquire() as open_conn, CallerTransaction(open_conn):
        # the AP data transaction stays open: the load and the LSF commit below would time out on a lock it held
        await epochs.touch(ap, ["state:TX"], conn=open_conn, lane=AP)
        await _load(held.pool, _file(tmp_path, ["TX", "AZ", "TX"], "lsf"), stamp, lane=LSF, version=lsf)
        assert {"lsf:state:TX", "lsf:state:AZ"} <= (await epochs.snapshot()).pending
        committed = await _commit(held.pool, epochs, lsf, LSF)
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("lsf:state:TX") == committed and snapshot.epoch("lsf:state:AZ") == committed
    assert not {"lsf:state:TX", "lsf:state:AZ"} & snapshot.pending
    whole = await _row(held.pool, WHOLE)
    assert whole is not None and int(whole["last_epoch"]) >= stamp
    await _commit(held.pool, epochs, ap, AP)
    assert (await epochs.snapshot()).pending == frozenset()


async def test_a_default_load_raises_the_scopes_own_last_epoch_and_names_no_lane(held: _Held, tmp_path: Path) -> None:
    stamp = next_epoch()
    await _load(held.pool, _file(tmp_path, ["NV"], "plain"), stamp)
    row = await _row(held.pool, "lsf:state:NV")
    assert row is not None and int(row["last_epoch"]) == stamp and row["pending"] is None
    assert await _row(held.pool, "*lane:lsf|lsf:state:NV") is None
