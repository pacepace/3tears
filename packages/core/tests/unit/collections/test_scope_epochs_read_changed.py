"""``ScopeEpochs._read_changed`` continues a scope leg that filled its half page past the statement's last row, never
reading the leg again from its start (sweep R15). Run against a real table (:mod:`scope_epochs_db`)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.scope_epochs import ScopeEpochs

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb


class _Counted(EpochsCollection):
    """the epochs table's collection whose pool counts the rows each read outside a transaction answers."""

    def __init__(self, db: EpochsDb) -> None:
        super().__init__(db)
        self.rows = 0
        pool = db.pool
        counted = self

        class _Pool:
            async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
                answered = await pool.fetch(sql, *params)
                counted.rows += len(answered)
                return answered

            def acquire(self) -> Any:
                return pool.acquire()

        self.required_l3_pool = _Pool()


async def _write(db: EpochsDb, epochs: ScopeEpochs, scopes: Iterable[str]) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        version = await epochs.begin(conn=conn)
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.commit(version, set(scopes), conn=conn)
    return version


async def test_a_change_of_more_scopes_than_half_a_page_reads_each_changed_scope_once() -> None:
    """Flips if a change whose scopes fill a leg's half page has the leg read again from its start: the statement's
    rows are thrown away and read again (10 scopes moved, half a page 3: 13 scope rows read where 10 are enough). The
    read still answers what a whole read answers."""
    db = EpochsDb()
    writer = ScopeEpochs(EpochsCollection(db))  # type: ignore[arg-type]
    await _write(db, writer, {"state:VA"})
    collection = _Counted(db)
    reader = ScopeEpochs(collection, page_size=8)  # type: ignore[arg-type]
    await reader.snapshot()
    changed = {f"race:r{index:02d}" for index in range(10)}
    version = await _write(db, writer, changed)
    collection.rows = 0

    snapshot = await reader.snapshot()

    assert all(snapshot.epoch(scope) == version for scope in changed)
    assert snapshot == await ScopeEpochs(EpochsCollection(db)).snapshot()  # type: ignore[arg-type]
    # the writer's record, and each moved scope once
    assert collection.rows == 1 + len(changed), collection.rows
