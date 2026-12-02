"""A bulk load under a writer lane (``ScopeEpochs``' "Lanes"; ``SqlL3Backend.load_files(lane=...)``): every epoch heard.

A load commits its own transactions, so it touches the scopes its files' rows name in a transaction of its own before
its rows. Before lanes reached it, that touch raised ``last_epoch`` on the scopes' own rows: the lane's commit, which
moves exactly the scopes its marks name, never moved a loaded scope (no mark named it), nor heard the load's stamp, and a
scope with no row yet stayed at 0 until some other commit made it. Now a load under a lane marks the lane's marks of its
scopes pending by the write, in as many statements as before, so its commit moves every one.

Run against the real table (:mod:`scope_epochs_db`: DuckDB, its transactions) with the store's direct-pool load; the
loaded rows themselves are kept by the stand-in connection's copy.
"""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]
import pytest

from threetears.core.backends.protocol import LoadFile
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled
from threetears.core.collections.scope_epochs import WHOLE, ScopeEpochs, WriterLease
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    next_epoch,
    row_versions,
    touch_last_epoch_sql,
)
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA

from packages.core.tests.unit.collections.scope_epochs_db import TABLE, Conn, EpochsCollection, EpochsDb

LSF = "lsf"
AP = "ap"
_SCOPE = "state_code"
_RESULTS = "lsf_results"
_QUOTED = f'"{TABLE}"'

#: an LSF-shaped versioned table whose scopes are the epochs table's ``lsf:state:<code>``
_SCHEMA = TableSchema(
    name=_RESULTS,
    primary_key=(_SCOPE, "geo"),
    columns=[Column(_SCOPE, STRING_TYPE), Column("geo", STRING_TYPE), Column("votes", BIGINT_TYPE)],
    tenancy=TENANT_BY_SCHEMA,
    row_epoch=row_versions(_SCOPE, epochs=TABLE, scope_prefix="lsf:state:"),
    l1_eviction=Declared(Policy.EVICTABLE, "a test's versioned table"),
)


class _LoadConn(Conn):
    """a connection of the epochs database that also takes a load's copy, keeping its rows."""

    def __init__(self, db: EpochsDb, conn_id: int, copied: list[dict[str, Any]]) -> None:
        super().__init__(db, conn_id)
        self._copied = copied

    async def copy_records_to_table(self, table_name: str, *, records: Any, columns: Any, **_: Any) -> str:
        self._copied.extend(dict(zip(columns, record, strict=True)) for record in records)
        return f"COPY {len(records)}"


class _LoadPool:
    """the direct pool the store loads through: the epochs table's connections, its copies kept."""

    def __init__(self, db: EpochsDb) -> None:
        self._db = db
        self._ids = iter(range(1000, 10_000))
        self.copied: list[dict[str, Any]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return await self._db.pool.fetch(sql, *params)

    @asynccontextmanager
    async def _acquire(self) -> AsyncIterator[_LoadConn]:
        yield _LoadConn(self._db, next(self._ids), self.copied)

    def acquire(self) -> Any:
        return self._acquire()


def _file(tmp_path: Path, states: list[str], name: str = "part.parquet") -> LoadFile:
    rows = [{_SCOPE: state, "geo": f"g{index}", "votes": index} for index, state in enumerate(states)]
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    path = tmp_path / name
    path.write_bytes(sink.getvalue())
    return LoadFile(url=path.as_uri(), rows=len(rows))


async def _load(pool: _LoadPool, file: LoadFile, stamp: int, **lane: Any) -> None:
    store = SqlL3Backend(pool)
    store.register_schema(_RESULTS, _SCHEMA)
    await store.load_files(
        _RESULTS,
        [file],
        columns=[_SCOPE, "geo", "votes"],
        constants={EPOCH_COLUMN: stamp},
        rows_per_transaction=2,
        timeout_ms=10_000,
        **lane,
    )


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str | None) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane)
    raise AssertionError("the caller's transaction swallowed what begin raised")


async def _commit(db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str | None) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane)
    raise AssertionError("the caller's transaction swallowed what commit raised")


def _epochs(db: EpochsDb) -> ScopeEpochs:
    return ScopeEpochs(EpochsCollection(db), lanes=(AP, LSF))  # type: ignore[arg-type]


async def test_a_lane_s_load_of_a_new_and_an_existing_scope_is_moved_by_the_lane_s_commit(tmp_path: Path) -> None:
    """Flips if a load under a lane leaves a scope it wrote unmoved by the lane's commit (the load touched the scope's
    own row, which no mark names), misses a scope that had no row yet, leaves anything pending, or its stamp unheard
    by the next begin (the commit folds its marks' ``last_epoch`` into the version row)."""
    db = EpochsDb()
    epochs = _epochs(db)
    pool = _LoadPool(db)
    # lsf:state:TX exists, committed by an earlier write of the lane; lsf:state:AZ has never had a row
    earlier = await _begin(db, epochs, LSF)
    first_conn = db.connection()
    async with CallerTransaction(first_conn):
        await epochs.touch(earlier, ["lsf:state:TX"], conn=first_conn, lane=LSF)
    before = await _commit(db, epochs, earlier, LSF)
    assert "lsf:state:AZ" not in db.rows()

    version = await _begin(db, epochs, LSF)
    stamp = next_epoch()
    await _load(pool, _file(tmp_path, ["TX", "AZ", "TX"]), stamp, lane=LSF, write_version=version)
    assert len(pool.copied) == 3
    held = await epochs.snapshot()
    assert {"lsf:state:TX", "lsf:state:AZ"} <= held.pending, "a reader saw the lane's loaded scopes as committed"
    assert held.epoch("lsf:state:TX") == before and held.epoch("lsf:state:AZ") == 0

    committed = await _commit(db, epochs, version, LSF)
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("lsf:state:TX") == committed, "the lane's commit left an existing loaded scope unmoved"
    assert snapshot.epoch("lsf:state:AZ") == committed, "the lane's commit missed a scope the load wrote first"
    assert snapshot.pending == frozenset() and snapshot.writing is None
    assert await epochs.settled() == snapshot
    rows = db.rows()
    assert int(rows[WHOLE]["last_epoch"]) >= stamp, (
        "the load's stamp never reached the version row: begin won't hear it"
    )
    # the scopes' own rows carry no stamp of the lane's load: its stamps are on the lane's marks alone
    assert rows["lsf:state:AZ"]["last_epoch"] is None


async def test_a_lane_s_load_sends_as_many_touch_statements_as_a_default_load(tmp_path: Path) -> None:
    """Flips if a load under a lane sends more statements to L3 than a default-lane load (election night: one touch
    statement a file's batch of scopes either way), or touches anything but the lane's marks."""
    db = EpochsDb()
    epochs = _epochs(db)
    pool = _LoadPool(db)
    version = await _begin(db, epochs, LSF)
    stamp = next_epoch()
    since = len(db.sent)
    await _load(pool, _file(tmp_path, ["TX", "AZ", "GA"]), stamp, lane=LSF, write_version=version)
    [(_, sql, params)] = db.statements(since)
    marks = ["*lane:lsf|lsf:state:AZ", "*lane:lsf|lsf:state:GA", "*lane:lsf|lsf:state:TX"]
    # the lane's record, and its marks' key range: the withheld marks read by key, never a filter over the table
    assert params == (stamp, marks, version, "*lane:lsf", "*lane:lsf|", "*lane:lsf}")
    assert sql.startswith(f"INSERT INTO {_QUOTED} ") and "pending = GREATEST" in sql
    assert "WHERE scope = $4::text" in sql and '"scope" COLLATE "C" >= $5 AND "scope" COLLATE "C" < $6' in sql
    # the marks locked first, in key order, inside the one statement (two touches of the same marks otherwise
    # deadlock on YugabyteDB: row_epoch.touch_last_epoch_sql says why)
    assert "ORDER BY scope FOR UPDATE) AS locked) >= 0" in sql


async def test_a_default_load_sends_exactly_today_s_touch(tmp_path: Path) -> None:
    """Flips if a load naming no lane sends anything but today's one statement: the scopes' own ``last_epoch`` raised
    with the load's stamp (``touch_last_epoch_sql``), no lane mark, no pending, no fence."""
    db = EpochsDb()
    pool = _LoadPool(db)
    stamp = next_epoch()
    await _load(pool, _file(tmp_path, ["TX", "AZ"]), stamp)
    assert [(sql, params) for _, sql, params in db.sent] == [
        (touch_last_epoch_sql(_QUOTED), (stamp, ["lsf:state:AZ", "lsf:state:TX"]))
    ]
    rows = db.rows()
    assert set(rows) == {"lsf:state:AZ", "lsf:state:TX"}
    assert all(row["pending"] is None and row["last_epoch"] == stamp for row in rows.values())


async def test_a_lane_s_load_whose_write_ended_meanwhile_is_still_heard_by_the_lane_s_next_commit(
    tmp_path: Path,
) -> None:
    """Flips if a load that outlived its lane's write (the write committed while the load ran) leaves a scope it wrote
    unmoved for good: its marks stay pending, so the lane's next commit moves them (no fence refuses the load: a load
    commits its own transactions, so a fence could hold nothing over its rows)."""
    db = EpochsDb()
    epochs = _epochs(db)
    pool = _LoadPool(db)
    version = await _begin(db, epochs, LSF)
    await _commit(db, epochs, version, LSF)
    await _load(pool, _file(tmp_path, ["TX"]), next_epoch(), lane=LSF, write_version=version)
    assert len(pool.copied) == 1
    assert "lsf:state:TX" in (await epochs.snapshot()).pending
    later = await _begin(db, epochs, LSF)
    committed = await _commit(db, epochs, later, LSF)
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("lsf:state:TX") == committed and snapshot.pending == frozenset()


async def test_a_lane_s_load_never_moves_with_the_other_lane_s_commit(tmp_path: Path) -> None:
    """Flips if the AP lane's commit moves a scope the LSF lane's load wrote: it stays pending until LSF commits."""
    db = EpochsDb()
    epochs = _epochs(db)
    pool = _LoadPool(db)
    lsf = await _begin(db, epochs, LSF)
    ap = await _begin(db, epochs, AP)
    await _load(pool, _file(tmp_path, ["NV"]), next_epoch(), lane=LSF, write_version=lsf)
    await _commit(db, epochs, ap, AP)
    snapshot = await epochs.snapshot()
    assert "lsf:state:NV" in snapshot.pending and snapshot.epoch("lsf:state:NV") == 0
    committed = await _commit(db, epochs, lsf, LSF)
    assert (await epochs.snapshot()).epoch("lsf:state:NV") == committed


async def test_a_lane_load_names_the_lane_s_write() -> None:
    """Flips if a load under a lane is taken without its write's version, or under a name no lane may have."""
    db = EpochsDb()
    store = SqlL3Backend(_LoadPool(db))
    store.register_schema(_RESULTS, _SCHEMA)
    arguments: dict[str, Any] = {
        "columns": [_SCOPE, "geo", "votes"],
        "constants": {EPOCH_COLUMN: next_epoch()},
        "rows_per_transaction": 2,
        "timeout_ms": 10_000,
    }
    with pytest.raises(ValueError, match="write_version"):
        await store.load_files(_RESULTS, [], lane=LSF, **arguments)
    with pytest.raises(ValueError, match="lane's name"):
        await store.load_files(_RESULTS, [], lane="LSF|x", write_version=1, **arguments)
    assert db.sent == []


class _Lease:
    """a lease factory whose keys are held or free as a test says."""

    def __init__(self) -> None:
        self.held_keys: set[str] = {"writer"}

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


async def test_a_load_of_a_write_begun_withheld_that_lands_after_its_abandon_is_never_moved(tmp_path: Path) -> None:
    """Flips if a load of a write begun withheld whose writer died, still landing in L3 after a reader abandoned the
    write (a hub's ``load_files`` request in flight when the pod died: its touch has no fence), marks its scopes pending
    by the write, so the lane's next commit moves them and readers are shown rows the dead write left part way. Both a
    scope the dead write touched before the abandon and one it had not are held; the next write's own scopes move."""
    db = EpochsDb()
    lease = _Lease()
    writer = ScopeEpochs(
        EpochsCollection(db),  # type: ignore[arg-type]
        lanes=(AP, LSF),
        writer=WriterLease(lease, "writer"),  # type: ignore[arg-type]
    )
    pool = _LoadPool(db)
    conn = db.connection()
    async with CallerTransaction(conn):
        dead = await writer.begin(conn=conn, lane=LSF, withheld=True)
    await _load(pool, _file(tmp_path, ["TX"], "before.parquet"), next_epoch(), lane=LSF, write_version=dead)
    lease.held_keys.clear()  # the writer died: its lease lapsed, and a reader abandons its write
    reader = ScopeEpochs(EpochsCollection(db), writer=WriterLease(lease, "writer"))  # type: ignore[arg-type]
    abandoned = await reader.settled()
    assert not isinstance(abandoned, Unsettled) and abandoned.withheld == {"lsf:state:TX"}

    # the dead write's request still in flight lands its files after the abandon: a scope it touched, and a new one
    await _load(pool, _file(tmp_path, ["TX", "NV"], "after.parquet"), next_epoch(), lane=LSF, write_version=dead)
    marks = db.rows()
    assert {int(marks[f"*lane:lsf|lsf:state:{state}"]["pending"]) for state in ("TX", "NV")} == {-dead}, (
        "a load of the abandoned write landed its marks pending by the write: the next commit moves them"
    )

    lease.held_keys.add("writer")
    version = await _begin(db, writer, LSF)
    await _load(pool, _file(tmp_path, ["GA"], "next.parquet"), next_epoch(), lane=LSF, write_version=version)
    committed = await _commit(db, writer, version, LSF)
    snapshot = await reader.snapshot()
    assert snapshot.epoch("lsf:state:GA") == committed
    assert snapshot.epoch("lsf:state:TX") == 0 and snapshot.epoch("lsf:state:NV") == 0, (
        "the next commit moved a scope only the abandoned write's late load wrote"
    )
    assert snapshot.withheld == {"lsf:state:TX", "lsf:state:NV"}
