"""A commit says which scopes it moved (``CommittedEpoch``), and the writer's record of the held scopes says when each
pending mark was written (``EpochSnapshot.holders_since``).

WHY (reports, 2026-12-13): a commit-gated fold takes each commit's moved scopes and epoch (``DeltaFolds.settled``);
``commit`` answered the epoch alone, though it holds the moved scopes, so the writer would have read them again. And an
operator's check before a pod roll must say since when a scope has been left withheld; the pending read already holds
the column.

Run against a real table (:mod:`scope_epochs_db`), as the other epochs tests are.
"""

from __future__ import annotations

from typing import Any

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.scope_epochs import CommittedEpoch, ScopeEpochs, WriterLease

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

LSF = "lsf"
MOVED = tuple(f"lsf:state:S{index}" for index in range(5))
WITHHELD = "lsf:state:IL"


class _Lease:
    async def held(self, key: str) -> str | None:
        return "pod-a"


def _epochs(db: EpochsDb, **kwargs: Any) -> ScopeEpochs:
    return ScopeEpochs(
        EpochsCollection(db),  # type: ignore[arg-type]
        writer=WriterLease(_Lease(), "writer"),  # type: ignore[arg-type]
        **kwargs,
    )


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str | None = None, **kwargs: Any) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane, **kwargs)
    raise AssertionError("the caller's transaction swallowed what begin raised")


async def _commit(
    db: EpochsDb, epochs: ScopeEpochs, version: int, scopes: tuple[str, ...], lane: str | None = None, **kwargs: Any
) -> CommittedEpoch:
    conn = db.connection()
    async with CallerTransaction(conn):
        if lane is not None:
            await epochs.touch(version, scopes, conn=conn, lane=lane)
            scopes = ()
        return await epochs.commit(version, scopes, conn=conn, lane=lane, **kwargs)
    raise AssertionError("the caller's transaction swallowed what commit raised")


async def test_a_commit_names_the_scopes_it_moved_and_never_one_it_withheld() -> None:
    """Flips if a commit that moves five scopes and withholds one answers other than exactly the five, each at the
    commit's epoch, or stops being the epoch an int caller used."""
    db = EpochsDb()
    epochs = _epochs(db)
    first = await _begin(db, epochs)
    await _commit(db, epochs, first, (WITHHELD,))
    version = await _begin(db, epochs)
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.touch(version, (WITHHELD,), conn=conn)
        answer = await epochs.commit(version, MOVED, conn=conn, withheld=(WITHHELD,))
    assert isinstance(answer, CommittedEpoch) and isinstance(answer, int)
    assert answer == version and int(answer) == version, "still the commit epoch wherever an int was used"
    assert answer.moved == frozenset(MOVED), "exactly the five moved, the withheld one left out"
    assert dict(answer.settled) == dict.fromkeys(MOVED, version)
    snapshot = await _epochs(db).snapshot()
    assert WITHHELD in snapshot.withheld and all(snapshot.epoch(scope) == version for scope in MOVED)


async def test_a_lane_s_commit_names_its_marks_by_the_scope_each_holds() -> None:
    """Flips if a lane's commit names its marks' keys (``*lane:...|scope``) rather than the scopes the caller named."""
    db = EpochsDb()
    epochs = _epochs(db, lanes=(LSF,))
    version = await _begin(db, epochs, LSF)
    answer = await _commit(db, epochs, version, MOVED, LSF)
    assert answer.moved == frozenset(MOVED)
    assert dict(answer.settled) == dict.fromkeys(MOVED, int(answer))


async def test_an_abandon_reports_no_scope_moved_and_the_held_read_says_since_when() -> None:
    """Flips if an abandon of a write begun withheld moves (and so would report) a scope, or if the writer's record of
    the held scopes loses when each withheld mark was written: the pending read already selects ``date_updated``, so
    it costs no read more (statements counted)."""
    db = EpochsDb()
    epochs = _epochs(db, lanes=(LSF,))
    first = await _begin(db, epochs, LSF)
    await _commit(db, epochs, first, MOVED, LSF)
    dead = await _begin(db, epochs, LSF, withheld=True)
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.touch(dead, MOVED, conn=conn, lane=LSF)
    conn = db.connection()
    async with CallerTransaction(conn):
        assert await epochs.abandon_own(dead, conn=conn, lane=LSF) is True
    before = len(db.statements())
    held = await _epochs(db, lanes=(LSF,)).held()
    assert held.withheld == frozenset(MOVED), "the abandon moved nothing: every scope stays withheld"
    assert all(held.epoch(scope) == first for scope in MOVED)
    marks = {key for key in held.holders if held.holders[key] < 0}
    assert marks and set(held.holders_since) >= marks, "each withheld mark says when it was written"
    assert len(db.statements(before)) == 2, "the pending rows and the held scopes' own rows: no read more"
