"""A fresh number with no data change (``ScopeEpochs.fresh_version``; reports, the owner's ruling of 2026-12-11 19:46Z:
the hand rebuild of one report's files takes a fresh version number).

Run against a real table (:mod:`scope_epochs_db`: DuckDB, its transactions, and the row locks PostgreSQL would take):

- numbers strictly rise across interleaved data commits and fresh takes, and no commit ever takes a number handed out;
- a lane begun before a take commits above it, so a commit is never labelled at or below a number handed out after it
  began;
- a take moves no scope, no data version, no write in progress, sends no row message, and a reader reading its change
  after it reads the same snapshot, in one statement;
- the take answers the data's version as it found it;
- a table no write has taken the lanes' counter on refuses, changing nothing.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.scope_epochs import (
    WHOLE,
    FreshVersion,
    FreshVersionRefusedError,
    ScopeEpochs,
)

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

AP = "ap"
LSF = "lsf"


class _Heard(EpochsCollection):
    """the epochs' collection, counting every row message a committed transaction sends (each key enrolled)."""

    def __init__(self, db: EpochsDb) -> None:
        super().__init__(db)
        self.keys: list[Any] = []

    async def invalidate_cache_many(self, keys: Any, **_: Any) -> None:
        self.keys.extend(keys)


def _epochs(
    db: EpochsDb, collection: EpochsCollection | None = None, *, lanes: Iterable[str] = (AP, LSF)
) -> ScopeEpochs:
    return ScopeEpochs(collection or EpochsCollection(db), lanes=tuple(lanes))  # type: ignore[arg-type]


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str | None) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane)
    raise AssertionError("the caller's transaction swallowed what begin raised")


async def _touch(db: EpochsDb, epochs: ScopeEpochs, version: int, scopes: Iterable[str], lane: str | None) -> None:
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.touch(version, scopes, conn=conn, lane=lane)


async def _commit(db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str | None) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane)
    raise AssertionError("the caller's transaction swallowed what commit raised")


async def _fresh(db: EpochsDb, epochs: ScopeEpochs) -> FreshVersion:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.fresh_version(conn=conn)
    raise AssertionError("the caller's transaction swallowed what fresh_version raised")


async def test_numbers_strictly_rise_across_interleaved_commits_and_fresh_takes() -> None:
    """Flips if a fresh take hands out a number a begin or a commit took before, or one a later commit takes again."""
    db = EpochsDb()
    epochs = _epochs(db)
    taken: list[int] = []
    fresh: list[int] = []
    committed: list[int] = []
    ap = await _begin(db, epochs, AP)
    taken.append(ap)
    await _touch(db, epochs, ap, ["state:VA"], AP)
    fresh.append((await _fresh(db, epochs)).version)
    lsf = await _begin(db, epochs, LSF)
    taken.append(lsf)
    await _touch(db, epochs, lsf, ["lsf:state:VA"], LSF)
    committed.append(await _commit(db, epochs, ap, AP))
    fresh.append((await _fresh(db, epochs)).version)
    fresh.append((await _fresh(db, epochs)).version)
    committed.append(await _commit(db, epochs, lsf, LSF))
    again = await _begin(db, epochs, AP)
    taken.append(again)
    await _touch(db, epochs, again, ["state:GA"], AP)
    fresh.append((await _fresh(db, epochs)).version)
    committed.append(await _commit(db, epochs, again, AP))

    # in the order each number was handed out: begins, fresh takes and commit epochs, one rising sequence
    order = [ap, fresh[0], lsf, committed[0], fresh[1], fresh[2], committed[1], again, fresh[3], committed[2]]
    assert order == sorted(order) and len(set(order)) == len(order), order
    assert not set(fresh) & set(committed), "a commit took a number handed out with no data change"
    assert not set(fresh) & set(taken)


async def test_a_lane_begun_before_a_take_commits_above_it() -> None:
    """Flips if a write begun before the take commits at its own version, below the number handed out after it began:
    its change would be labelled below a number already used to name a rewrite of the data before it."""
    db = EpochsDb()
    epochs = _epochs(db)
    ap = await _begin(db, epochs, AP)
    await _touch(db, epochs, ap, ["state:VA"], AP)
    taken = await _fresh(db, epochs)
    assert taken.version > ap
    epoch = await _commit(db, epochs, ap, AP)
    assert epoch > taken.version
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("state:VA") == epoch and snapshot.version == epoch


async def test_a_take_changes_no_data_and_wakes_no_reader() -> None:
    """Flips if a fresh take moves the data's version, a scope's epoch or a write in progress, sends a row message, or a
    reader's next read of its change finds anything changed or reads more than its one statement."""
    db = EpochsDb()
    heard = _Heard(db)
    epochs = _epochs(db, heard)
    reader = ScopeEpochs(EpochsCollection(db))  # type: ignore[arg-type]
    ap = await _begin(db, epochs, AP)
    await _touch(db, epochs, ap, ["state:VA", "state:GA"], AP)
    first = await _commit(db, epochs, ap, AP)
    lsf = await _begin(db, epochs, LSF)
    await _touch(db, epochs, lsf, ["lsf:state:VA"], LSF)
    before = await reader.snapshot()
    rows = db.rows()
    messages = len(heard.keys)

    taken = await _fresh(db, epochs)

    assert taken.committed == first == before.version
    assert len(heard.keys) == messages, "the take sent a row message: every replica's reader would be woken"
    after = db.rows()
    changed = {scope for scope in after if after[scope] != rows[scope]}
    assert changed == {WHOLE}
    held = {k: v for k, v in rows[WHOLE].items() if k not in ("issued", "date_updated")}
    assert {k: v for k, v in after[WHOLE].items() if k not in ("issued", "date_updated")} == held
    sent = len(db.sent)
    snapshot = await reader.snapshot()
    assert len(db.statements(sent)) == 1, "a reader read more than its change after a take"
    assert snapshot.version == before.version
    assert dict(snapshot.epochs) == dict(before.epochs)
    assert snapshot.writing == before.writing and snapshot.pending == before.pending


async def test_a_table_no_write_took_the_counter_on_refuses_and_changes_nothing() -> None:
    """Flips if a take on a table written by the default lane alone hands out a number its next begin takes again."""
    db = EpochsDb()
    default = ScopeEpochs(EpochsCollection(db))  # type: ignore[arg-type]
    version = await _begin(db, default, None)
    await _commit(db, default, version, None)
    rows = db.rows()
    with pytest.raises(FreshVersionRefusedError):
        await _fresh(db, _epochs(db))
    assert db.rows() == rows
