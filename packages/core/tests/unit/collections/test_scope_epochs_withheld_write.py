"""A write begun withheld (``ScopeEpochs.begin(lane=..., withheld=True)``; ``ScopeEpochs``' "A write begun withheld"):
its scopes move only at its own commit. An abandon, or a later write of its lane that supersedes it, leaves every scope
it touched withheld, so readers keep what they hold and never see the rows it left part way.

WHY (reports, local stack 2026-12-01): an LSF update's writer was killed part way through its pages; once its lease
was free, a reader's ``settled()`` abandoned the write, which moved all 466 scopes it touched, and the pages showed its
newest senate run on 31 of the run's 35 races, its national rows missing, and the run never recorded.

Run against a real table (:mod:`scope_epochs_db`), as the lanes' tests are.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled
from threetears.core.collections.scope_epochs import EpochRecordBusyError, EpochSnapshot, ScopeEpochs, WriterLease

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

AP = "ap"
LSF = "lsf"
SCOPES = ("lsf:race:sn_AL1", "lsf:race:sn_TX1", "lsf:state:US")


class _Lease:
    """a lease factory whose keys are held or free as a test says."""

    def __init__(self) -> None:
        self.held_keys: set[str] = {"writer"}

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


def _epochs(db: EpochsDb, lease: _Lease, *, lanes: Iterable[str] = (AP, LSF), **kwargs: Any) -> ScopeEpochs:
    return ScopeEpochs(
        EpochsCollection(db),  # type: ignore[arg-type]
        lanes=tuple(lanes),
        writer=WriterLease(lease, "writer"),  # type: ignore[arg-type]
        **kwargs,
    )


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str | None, *, withheld: bool = False) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane, withheld=withheld)
    raise AssertionError("the caller's transaction swallowed what begin raised")


async def _write(db: EpochsDb, epochs: ScopeEpochs, version: int, scopes: Iterable[str], lane: str | None) -> None:
    conn = db.connection()
    async with CallerTransaction(conn):
        await epochs.touch(version, scopes, conn=conn, lane=lane)


async def _commit(
    db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str | None, *, release_from: Iterable[str] = ()
) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane, release_from=release_from)
    raise AssertionError("the caller's transaction swallowed what commit raised")


async def _settled_scopes(db: EpochsDb, lease: _Lease) -> tuple[EpochSnapshot, int]:
    """one LSF write committed whole, so every scope has an epoch a later read can be held to."""
    writer = _epochs(db, lease)
    version = await _begin(db, writer, LSF)
    await _write(db, writer, version, SCOPES, LSF)
    epoch = await _commit(db, writer, version, LSF)
    return await _epochs(db, lease, lanes=()).snapshot(), epoch


async def test_an_abandoned_write_begun_withheld_leaves_every_scope_it_touched_withheld() -> None:
    """Flips if an abandon publishes a write begun withheld: its scopes move to the dead write's version (today's
    abandon, for a write begun without it), so readers read the rows it left part way."""
    db, lease = EpochsDb(), _Lease()
    _, settled = await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    dead = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, dead, SCOPES[:2], LSF)
    await _write(db, writer, dead, SCOPES[2:], LSF)
    lease.held_keys.clear()  # the writer died: its lease lapsed

    reader = _epochs(db, lease, lanes=())
    snapshot = await reader.settled()

    assert not isinstance(snapshot, Unsettled), "the dead write was not abandoned"
    assert snapshot.writing is None
    assert {scope: snapshot.epoch(scope) for scope in SCOPES} == dict.fromkeys(SCOPES, settled), (
        "an abandon moved a scope of a write begun withheld"
    )
    assert snapshot.withheld == frozenset(SCOPES)
    with pytest.raises(ValueError, match="not the write in progress"):
        await _commit(db, writer, dead, LSF)


async def test_a_later_write_of_the_lane_leaves_withheld_what_a_dead_write_begun_withheld_left() -> None:
    """Flips if the lane's next write, superseding a dead write begun withheld, moves the scopes the dead write touched
    and it did not: its commit would publish the dead write's rows there."""
    db, lease = EpochsDb(), _Lease()
    _, settled = await _settled_scopes(db, lease)
    dead_writer = _epochs(db, lease)
    dead = await _begin(db, dead_writer, LSF, withheld=True)
    await _write(db, dead_writer, dead, SCOPES, LSF)

    recovery = _epochs(db, lease)
    version = await _begin(db, recovery, LSF)
    await _write(db, recovery, version, SCOPES[:1], LSF)
    epoch = await _commit(db, recovery, version, LSF)

    snapshot = await _epochs(db, lease, lanes=()).snapshot()
    assert snapshot.epoch(SCOPES[0]) == epoch, "the scope the recovery wrote did not move with its commit"
    assert {scope: snapshot.epoch(scope) for scope in SCOPES[1:]} == dict.fromkeys(SCOPES[1:], settled), (
        "the recovery's commit published a scope only the dead write touched"
    )
    assert snapshot.withheld == frozenset(SCOPES[1:])


async def test_a_write_begun_withheld_moves_every_scope_at_its_own_commit() -> None:
    """Flips if a write begun withheld holds back its own scopes at its own commit."""
    db, lease = EpochsDb(), _Lease()
    await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    version = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, version, SCOPES, LSF)
    epoch = await _commit(db, writer, version, LSF)

    snapshot = await _epochs(db, lease, lanes=()).snapshot()
    assert {scope: snapshot.epoch(scope) for scope in SCOPES} == dict.fromkeys(SCOPES, epoch)
    assert snapshot.withheld == frozenset() and snapshot.pending == frozenset() and snapshot.writing is None


async def test_scopes_a_dead_write_begun_withheld_left_move_once_a_later_write_touches_and_commits_them() -> None:
    """Flips if a scope withheld by a dead write stays withheld after a later write wrote it whole and committed."""
    db, lease = EpochsDb(), _Lease()
    await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    dead = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, dead, SCOPES, LSF)
    lease.held_keys.clear()
    assert not isinstance(await _epochs(db, lease, lanes=()).settled(), Unsettled)

    lease.held_keys.add("writer")
    version = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, version, SCOPES, LSF)
    epoch = await _commit(db, writer, version, LSF)

    snapshot = await _epochs(db, lease, lanes=()).snapshot()
    assert {scope: snapshot.epoch(scope) for scope in SCOPES} == dict.fromkeys(SCOPES, epoch)
    assert snapshot.withheld == frozenset()


async def test_the_other_lane_and_a_write_begun_without_it_keep_today_s_abandon() -> None:
    """Flips if begin's new option changes a write that does not take it: an abandon of a write begun without it still
    moves its scopes (the module's "A write whose writer is gone is abandoned")."""
    db, lease = EpochsDb(), _Lease()
    writer = _epochs(db, lease)
    version = await _begin(db, writer, LSF)
    await _write(db, writer, version, SCOPES, LSF)
    lease.held_keys.clear()

    snapshot = await _epochs(db, lease, lanes=()).settled()

    assert not isinstance(snapshot, Unsettled)
    assert {scope: snapshot.epoch(scope) for scope in SCOPES} == dict.fromkeys(SCOPES, snapshot.version)
    assert snapshot.withheld == frozenset()


async def test_the_default_lane_cannot_begin_withheld() -> None:
    """Flips if a write of the default lane is begun withheld: its record is the data's version row, which holds no
    mark of it."""
    db, lease = EpochsDb(), _Lease()
    with pytest.raises(ValueError, match="names its lane"):
        await _begin(db, _epochs(db, lease), None, withheld=True)


async def test_a_mark_pending_by_a_gone_withheld_write_is_never_moved_by_another_commit() -> None:
    """Flips if a mark left pending by a write begun withheld after its abandon withheld its other marks (a load's
    touch that raced the abandon, so it read the write still in progress) is moved by the next write's commit."""
    db, lease = EpochsDb(), _Lease()
    _, settled = await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    dead = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, dead, SCOPES[:1], LSF)
    lease.held_keys.clear()
    assert not isinstance(await _epochs(db, lease, lanes=()).settled(), Unsettled)
    # the raced touch: the dead write's mark of another scope, pending by the write
    conn = db.connection()
    async with CallerTransaction(conn):
        await conn.execute(
            'UPDATE "scope_epochs" SET pending = $1, date_updated = now() WHERE scope = $2',
            dead,
            f"*lane:{LSF}|{SCOPES[1]}",
        )

    lease.held_keys.add("writer")
    version = await _begin(db, writer, LSF)
    await _write(db, writer, version, SCOPES[2:], LSF)
    epoch = await _commit(db, writer, version, LSF)

    snapshot = await _epochs(db, lease, lanes=()).snapshot()
    assert snapshot.epoch(SCOPES[2]) == epoch
    assert {scope: snapshot.epoch(scope) for scope in SCOPES[:2]} == dict.fromkeys(SCOPES[:2], settled), (
        "another write's commit moved a mark the gone withheld write left pending"
    )
    assert snapshot.withheld == frozenset(SCOPES[:2])


async def _abandon_own(db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str) -> bool:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.abandon_own(version, conn=conn, lane=lane)
    raise AssertionError("the caller's transaction swallowed what abandon_own raised")


def _undated(db: EpochsDb) -> dict[str, dict[str, Any]]:
    """every row of the table, its dates left out."""
    return {
        scope: {column: value for column, value in row.items() if not column.startswith("date_")}
        for scope, row in db.rows().items()
    }


async def test_a_writer_abandoning_its_own_write_begun_withheld_withholds_its_scopes_and_closes_it() -> None:
    """Reports' dev, 2026-12-13 05:41Z, the forecast loader waiting on itself. Flips if a writer that keeps its lease
    cannot close its own dead update at once: the write stays in progress until the lane's next begin, its scopes held
    by a write in progress (never only withheld), so the writer's note keeps its landed commits and the writer never
    begins again. Also flips if the abandon moves a scope, leaves the write in ``in_flight_from``, or changes anything
    when asked again."""
    db, lease = EpochsDb(), _Lease()
    _, settled = await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    dead = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, dead, SCOPES, LSF)
    reader = _epochs(db, lease, lanes=())
    held = await reader.settled()
    assert isinstance(held, Unsettled) and held.withheld == frozenset(), "the write stood in progress, its lease held"

    assert await _abandon_own(db, writer, dead, LSF) is True

    snapshot = await reader.settled()
    assert not isinstance(snapshot, Unsettled) and snapshot.writing is None, "the write was not closed"
    assert {scope: snapshot.epoch(scope) for scope in SCOPES} == dict.fromkeys(SCOPES, settled), (
        "the abandon moved a scope of a write begun withheld"
    )
    assert snapshot.withheld == frozenset(SCOPES)
    assert writer.in_flight_from is None
    with pytest.raises(ValueError, match="not the write in progress"):
        await _commit(db, writer, dead, LSF)
    before = _undated(db)
    assert await _abandon_own(db, writer, dead, LSF) is False
    assert _undated(db) == before, "an abandon asked again changed a row"


@pytest.mark.parametrize("withheld", [False, True])
async def test_a_writer_s_own_abandon_leaves_exactly_the_rows_a_reader_s_abandon_leaves(withheld: bool) -> None:
    """Flips if the own abandon moves, keeps or withholds anything other than a reader's abandon of the same write once
    its lease lapsed (every row the same, dates aside), or sends a statement a reader's abandon does not, so old pods
    and new roll side by side."""
    db, lease = EpochsDb(), _Lease()
    twin, twin_lease = EpochsDb(), _Lease()
    versions = []
    for each, each_lease in ((db, lease), (twin, twin_lease)):
        await _settled_scopes(each, each_lease)
        writer = _epochs(each, each_lease)
        version = await _begin(each, writer, LSF, withheld=withheld)
        await _write(each, writer, version, SCOPES, LSF)
        versions.append((writer, version))
    (writer, dead), (_, twin_dead) = versions
    assert dead == twin_dead

    since = len(db.statements())
    assert await _abandon_own(db, writer, dead, LSF) is True
    own = {sql for _conn, sql, _args in db.statements(since)}
    twin_lease.held_keys.clear()
    twin_since = len(twin.statements())
    assert not isinstance(await _epochs(twin, twin_lease, lanes=()).settled(), Unsettled)
    theirs = {sql for _conn, sql, _args in twin.statements(twin_since)}

    assert _undated(db) == _undated(twin)
    assert own <= theirs, f"the own abandon sent statements a reader's abandon does not: {sorted(own - theirs)}"


async def test_a_writer_s_own_abandon_is_refused_at_once_behind_an_open_data_transaction() -> None:
    """Flips if the own abandon waits on (or runs beside) a data transaction of the write still open, which holds the
    lane's record; or if it takes a lane this writer did not declare."""
    db, lease = EpochsDb(), _Lease()
    writer = _epochs(db, lease)
    version = await _begin(db, writer, LSF, withheld=True)
    conn = db.connection()
    async with CallerTransaction(conn):
        await writer.touch(version, SCOPES, conn=conn, lane=LSF)
        with pytest.raises(EpochRecordBusyError):
            await _abandon_own(db, writer, version, LSF)
    assert writer.in_flight_from == version
    with pytest.raises(ValueError, match="was not declared"):
        await _abandon_own(db, writer, version, "other")
    assert await _abandon_own(db, writer, version, LSF) is True


async def test_a_lane_commit_releasing_the_old_lane_moves_the_withheld_mark_a_dead_write_left_there() -> None:
    """``ScopeEpochs``' "A family of scopes moved to one lane" (reports' forecast scopes onto the ``lsf`` lane, the
    owner's ruling of 2026-12-11). Flips if a scope a dead write begun withheld on the ``ap`` lane left withheld stays
    withheld after an ``lsf`` write touches it and commits naming ``ap`` in ``release_from`` (it was never loaded
    again); or if that commit moves the old lane's mark of a scope it did not move, or one a write in progress there
    touched; or if a commit not naming the old lane moves its mark."""
    db, lease = EpochsDb(), _Lease()
    _, settled = await _settled_scopes(db, lease)
    writer = _epochs(db, lease)
    dead = await _begin(db, writer, AP, withheld=True)
    await _write(db, writer, dead, SCOPES, AP)
    lease.held_keys.clear()
    assert not isinstance(await _epochs(db, lease, lanes=()).settled(), Unsettled)
    lease.held_keys.add("writer")

    # a commit on the new lane not naming the old: the old lane's mark stands
    version = await _begin(db, writer, LSF)
    await _write(db, writer, version, SCOPES[:1], LSF)
    await _commit(db, writer, version, LSF)
    assert (await _epochs(db, lease, lanes=()).snapshot()).withheld == frozenset(SCOPES)

    # a write in progress on the old lane touches the third scope: its mark is pending, not withheld
    live = await _begin(db, writer, AP)
    await _write(db, writer, live, SCOPES[2:], AP)
    version = await _begin(db, writer, LSF)
    await _write(db, writer, version, (SCOPES[0], SCOPES[2]), LSF)
    epoch = await _commit(db, writer, version, LSF, release_from=(AP,))

    snapshot = await _epochs(db, lease, lanes=()).snapshot()
    assert snapshot.epoch(SCOPES[0]) == epoch
    assert SCOPES[0] not in snapshot.pending, "the old lane's withheld mark of a scope the commit moved stayed"
    assert snapshot.epoch(SCOPES[1]) == settled and snapshot.withheld == frozenset({SCOPES[1]}), (
        "a scope the commit did not move was released"
    )
    assert SCOPES[2] in snapshot.pending and snapshot.holders[f"*lane:{AP}|{SCOPES[2]}"] == live, (
        "a mark a write in progress touched was moved"
    )
