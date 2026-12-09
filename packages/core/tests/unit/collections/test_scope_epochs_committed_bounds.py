"""The committed bound of a scope under a write in progress (design "the copy applies finished loads under a write",
2.1, test T2): the newest write version whose change file of the scope has finished, so a copy may apply a file of
version ``V`` for scope ``S`` exactly when ``V <= bound(S)``.

Each case of the design's table, both directions: the finished write applies, the unfinished one does not. Judged by
each lane's own commit epoch of the scope, never by the scope's newest epoch: with lanes, another lane's commit moves a
scope's epoch past a write still running on it (reports' AP lane commits a state while its LSF lane's next load
writes it).

Run against the real table (:mod:`scope_epochs_db`: DuckDB, its transactions), as the lanes' tests are: the stamp is
the one ``ScopeEpochs.settled`` answers, and its reads send the statements they always sent.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled, committed_bounds, unscoped_bound
from threetears.core.collections.scope_epochs import ScopeEpochs, WriterLease

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

AP = "ap"
LSF = "lsf"
S = "lsf:state:VA"
T = "state:GA"
X = "state:TX"


class _Lease:
    """a lease factory whose keys are held or free as a test says."""

    def __init__(self) -> None:
        self.held_keys: set[str] = {"writer", "lsf"}

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


def _epochs(db: EpochsDb, *, lanes: Iterable[str] = (AP, LSF), lease: _Lease | None = None) -> ScopeEpochs:
    if lease is None:
        return ScopeEpochs(EpochsCollection(db), lanes=tuple(lanes))  # type: ignore[arg-type]
    return ScopeEpochs(
        EpochsCollection(db),  # type: ignore[arg-type]
        lanes=tuple(lanes),
        writer=WriterLease(lease, "writer"),  # type: ignore[arg-type]
        writers={LSF: WriterLease(lease, "lsf")},  # type: ignore[arg-type]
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
    db: EpochsDb, epochs: ScopeEpochs, version: int, lane: str | None, *, withheld: Iterable[str] = ()
) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, (), conn=conn, lane=lane, withheld=withheld)
    raise AssertionError("the caller's transaction swallowed what commit raised")


async def _load(db: EpochsDb, epochs: ScopeEpochs, lane: str | None, scopes: Iterable[str]) -> tuple[int, int]:
    """one write of ``lane`` touching ``scopes`` and committed whole: its version and commit epoch."""
    version = await _begin(db, epochs, lane)
    await _write(db, epochs, version, scopes, lane)
    return version, await _commit(db, epochs, version, lane)


async def _stamp(reader: ScopeEpochs) -> Unsettled:
    stamp = await reader.settled()
    assert isinstance(stamp, Unsettled), "the case needs a write in progress"
    return stamp


def _bounds(stamp: Unsettled) -> dict[str, Any]:
    table = committed_bounds(stamp)
    assert table.column_names == ["scope", "bound"]
    found = table.to_pydict()
    assert found["scope"] == sorted(found["scope"]), "the bounds come in scope order"
    return dict(zip(found["scope"], found["bound"], strict=True))


def _applies(bounds: dict[str, Any], scope: str, version: int) -> bool:
    bound = bounds.get(scope)
    return bound is not None and version <= bound


# -- the design's table, each row both directions --------------------------------------------------------------------


async def test_a_lane_s_running_write_is_held_and_its_last_finished_write_applies() -> None:
    """Flips if the running write's version passes the bound, or the write it follows (same lane) no longer does."""
    db = EpochsDb()
    writer = _epochs(db)
    first, committed = await _load(db, writer, LSF, [S, T])
    running = await _begin(db, writer, LSF)
    await _write(db, writer, running, [S], LSF)

    bounds = _bounds(await _stamp(_epochs(db, lanes=())))

    assert bounds[S] == committed
    assert _applies(bounds, S, first)
    assert not _applies(bounds, S, running)
    assert bounds[T] == committed, "a scope the running write never touched keeps its own epoch"


async def test_both_sides_a_scope_is_judged_by_the_lane_that_wrote_it_not_by_its_newest_epoch() -> None:
    """Flips if a running LSF write's version passes because the AP lane committed the scope past it, or if an AP
    write that finished a scope the LSF lane does not hold is held back by the LSF write still running."""
    db = EpochsDb()
    writer = _epochs(db)
    lsf_done, lsf_committed = await _load(db, writer, LSF, [S])
    running = await _begin(db, writer, LSF)
    await _write(db, writer, running, [S], LSF)
    ap_done, ap_committed = await _load(db, writer, AP, [S, T])

    stamp = await _stamp(_epochs(db, lanes=()))
    bounds = _bounds(stamp)

    assert stamp.epochs is not None and stamp.epochs[S] == ap_committed > running, (
        "the case: the AP lane's commit moved the scope past the LSF write still running on it"
    )
    assert bounds[S] == lsf_committed, "the LSF write is judged by the LSF lane's own commit of the scope"
    assert _applies(bounds, S, lsf_done)
    assert not _applies(bounds, S, running), "a half-written LSF file passed because the AP lane committed the scope"
    # the other direction: the AP lane wrote T and finished it while the LSF write runs; the LSF lane does not hold T
    assert bounds[T] == ap_committed
    assert _applies(bounds, T, ap_done)


async def test_a_write_its_lane_superseded_waits_though_another_lane_committed_the_scope_past_it() -> None:
    """Flips if a superseded write's version (writer gone, the lease taken by the next writer before any abandon) is
    judged by the scope's epoch, which another lane's commit moved past it."""
    db = EpochsDb()
    writer = _epochs(db)
    before, committed = await _load(db, writer, LSF, [S])
    superseded = await _begin(db, writer, LSF)
    await _write(db, writer, superseded, [S], LSF)
    following = await _begin(db, writer, LSF)
    await _write(db, writer, following, [S], LSF)
    _, ap_committed = await _load(db, writer, AP, [S])

    stamp = await _stamp(_epochs(db, lanes=()))
    bounds = _bounds(stamp)

    assert stamp.epochs is not None and stamp.epochs[S] == ap_committed > superseded
    assert bounds[S] == committed
    assert not _applies(bounds, S, superseded)
    assert not _applies(bounds, S, following)
    assert _applies(bounds, S, before)


async def test_a_scope_a_commit_withheld_keeps_its_withholding_write_out() -> None:
    """Flips if the version that withheld a scope (its rows there left part way) passes, or the one before stops."""
    db = EpochsDb()
    writer = _epochs(db)
    before, committed = await _load(db, writer, LSF, [S])
    withholding = await _begin(db, writer, LSF)
    await _write(db, writer, withholding, [S, T], LSF)
    await _commit(db, writer, withholding, LSF, withheld=[S])
    ap = await _begin(db, writer, AP)
    await _write(db, writer, ap, [X], AP)

    bounds = _bounds(await _stamp(_epochs(db, lanes=())))

    assert bounds[S] == committed
    assert _applies(bounds, S, before)
    assert not _applies(bounds, S, withholding)
    assert _applies(bounds, T, withholding), "a scope the same commit moved is finished at it"
    assert not _applies(bounds, X, ap)


async def test_an_abandoned_write_begun_withheld_never_applies() -> None:
    """Flips if a write begun withheld whose writer is gone passes once a reader's settle abandons it."""
    db, lease = EpochsDb(), _Lease()
    writer = _epochs(db, lease=lease)
    before, committed = await _load(db, writer, LSF, [S])
    dead = await _begin(db, writer, LSF, withheld=True)
    await _write(db, writer, dead, [S], LSF)
    ap = await _begin(db, writer, AP)
    await _write(db, writer, ap, [X], AP)
    lease.held_keys.discard("lsf")

    stamp = await _stamp(_epochs(db, lanes=(), lease=lease))
    bounds = _bounds(stamp)

    assert LSF not in stamp.writes, "the case: the reader's settle abandoned the LSF write"
    assert bounds[S] == committed
    assert _applies(bounds, S, before)
    assert not _applies(bounds, S, dead)


async def test_an_abandoned_write_not_begun_withheld_applies_once_abandoned() -> None:
    """Flips if a write the abandon committed (as today) is still held, or is passed before the abandon."""
    db, lease = EpochsDb(), _Lease()
    writer = _epochs(db, lease=lease)
    await _load(db, writer, LSF, [S])
    dead = await _begin(db, writer, LSF)
    await _write(db, writer, dead, [S], LSF)
    ap = await _begin(db, writer, AP)
    await _write(db, writer, ap, [X], AP)

    assert not _applies(_bounds(await _stamp(_epochs(db, lanes=(), lease=lease))), S, dead)
    lease.held_keys.discard("lsf")
    stamp = await _stamp(_epochs(db, lanes=(), lease=lease))

    assert LSF not in stamp.writes
    assert _applies(_bounds(stamp), S, dead)


async def test_a_late_load_of_a_gone_write_holds_its_version_and_every_later_one_out() -> None:
    """Flips if a late load's version (marked withheld after its lane committed: ``touch_lane_marks``) passes, or a
    later finished version of the lane passes over it, or the versions before it stop."""
    db = EpochsDb()
    writer = _epochs(db)
    before, _ = await _load(db, writer, LSF, [S])
    late = await _begin(db, writer, LSF, withheld=True)
    following, committed = await _load(db, writer, LSF, [S])
    ap = await _begin(db, writer, AP)
    await _write(db, writer, ap, [X], AP)
    # the late load's touch of a write begun withheld and superseded: the lane's mark of S withheld by its version
    conn = db.connection()
    async with CallerTransaction(conn):
        await conn.execute(
            'UPDATE "scope_epochs" SET pending = $1, date_updated = now() WHERE scope = $2', -late, f"*lane:{LSF}|{S}"
        )

    bounds = _bounds(await _stamp(_epochs(db, lanes=())))

    assert committed > late
    assert bounds[S] == late - 1
    assert not _applies(bounds, S, late)
    assert not _applies(bounds, S, following), "stale, never wrong: a version above the late load waits with it"
    assert _applies(bounds, S, before)


async def test_two_lanes_both_pending_hold_every_version_above_either_lane_s_commit() -> None:
    """Flips if a version above one lane's last commit of the scope passes because the other lane committed past it."""
    db = EpochsDb()
    writer = _epochs(db)
    lsf_done, lsf_committed = await _load(db, writer, LSF, [S])
    ap_done, _ = await _load(db, writer, AP, [S])
    lsf = await _begin(db, writer, LSF)
    await _write(db, writer, lsf, [S], LSF)
    ap = await _begin(db, writer, AP)
    await _write(db, writer, ap, [S], AP)

    bounds = _bounds(await _stamp(_epochs(db, lanes=())))

    assert bounds[S] == lsf_committed
    assert _applies(bounds, S, lsf_done)
    assert not _applies(bounds, S, ap_done), "conservative: the AP version is above the LSF lane's last commit"
    assert not _applies(bounds, S, lsf)
    assert not _applies(bounds, S, ap)


async def test_a_default_lane_write_beside_lanes_applies_nothing_of_its_scopes() -> None:
    """Flips if a scope's own row pending in a table with lanes (its commit epoch not its own) gets a bound."""
    db = EpochsDb()
    writer = _epochs(db)
    await _load(db, writer, LSF, [S, T])
    running = await _begin(db, writer, None)
    await _write(db, writer, running, [S], None)

    stamp = await _stamp(_epochs(db, lanes=()))
    bounds = _bounds(stamp)

    assert stamp.laned
    assert S in bounds and bounds[S] is None
    assert bounds[T] is not None, "a scope the default-lane write never touched keeps its epoch"
    assert unscoped_bound(stamp) is None


async def test_a_table_without_lanes_bounds_a_held_scope_at_its_own_epoch() -> None:
    """Flips if a writer declaring no lane gets anything but today's rule: a held scope at its last committed epoch."""
    db = EpochsDb(issued=False)
    writer = _epochs(db, lanes=())
    first, committed = await _load(db, writer, None, [S])
    running = await _begin(db, writer, None)
    await _write(db, writer, running, [S], None)

    stamp = await _stamp(_epochs(db, lanes=()))
    bounds = _bounds(stamp)

    assert not stamp.laned
    assert bounds[S] == committed == first
    assert not _applies(bounds, S, running)
    assert unscoped_bound(stamp) == committed


# -- the unscoped bound ----------------------------------------------------------------------------------------------


async def test_the_unscoped_bound_is_each_writing_lane_s_own_last_commit() -> None:
    """Flips if a table with no scope is bounded by the data's version, which another lane's commit moved past a write
    still running, or if a lane's record epoch is not its last commit."""
    db = EpochsDb()
    writer = _epochs(db)
    _, lsf_committed = await _load(db, writer, LSF, [S])
    running = await _begin(db, writer, LSF)
    await _write(db, writer, running, [S], LSF)
    _, ap_committed = await _load(db, writer, AP, [T])

    stamp = await _stamp(_epochs(db, lanes=()))

    assert stamp.version == ap_committed > running
    assert stamp.lane_epochs[f"*lane:{LSF}"] == lsf_committed
    assert stamp.lane_epochs[f"*lane:{AP}"] == ap_committed
    assert unscoped_bound(stamp) == lsf_committed


def test_a_stamp_naming_no_scopes_or_no_writes_applies_nothing() -> None:
    """Flips if a writer's record that names no scopes, no holders or no writes (an older writer, a hand-built stamp)
    lets any version through: nothing tells which writes finished."""
    bare = Unsettled("a write is in progress")
    assert committed_bounds(bare).num_rows == 0
    assert unscoped_bound(bare) is None
    held = Unsettled("a long write", epochs={S: 4, T: 4}, pending=frozenset({S}), version=4)
    bounds = _bounds(held)
    assert bounds == {S: None, T: 4}, "a scope pending with no row holding it got a bound"
    assert unscoped_bound(held) is None


# -- the reads stay the reads they were --------------------------------------------------------------------------------


async def test_the_snapshot_keeps_lane_epochs_with_the_statements_it_always_sent() -> None:
    """Flips if keeping the lane rows' epochs adds a statement to a read, or a read of the changes answers other lane
    epochs (or other bounds) than a whole read does."""
    db = EpochsDb()
    writer = _epochs(db)
    reader = _epochs(db, lanes=())
    await reader.snapshot()
    steps: list[int] = []

    async def read() -> None:
        before = len(db.sent)
        await reader.snapshot()
        steps.append(len(db.statements(before)))

    _, lsf_committed = await _load(db, writer, LSF, [S])
    await read()
    running = await _begin(db, writer, LSF)
    await read()
    await _write(db, writer, running, [S], LSF)
    await read()
    _, ap_committed = await _load(db, writer, AP, [S, T])
    await read()
    stamp = await _stamp(reader)

    assert steps == [1, 1, 1, 1], "a read of the changes sent other than its one statement"
    assert stamp.lane_epochs[f"*lane:{LSF}|{S}"] == lsf_committed
    assert stamp.lane_epochs[f"*lane:{AP}|{S}"] == ap_committed
    whole = await _stamp(_epochs(db, lanes=()))
    assert dict(stamp.lane_epochs) == dict(whole.lane_epochs)
    assert _bounds(stamp) == _bounds(whole)
