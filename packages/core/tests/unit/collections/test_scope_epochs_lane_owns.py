"""Lanes own scope families (``ScopeEpochs(owns=LaneOwnership(...))``; ``ScopeEpochs``' "Lanes own scope families").

The rule every reader of reports obeys -- a row counts for a state only once that state committed at the row's write
(``complete_copy.committed_bounds``) -- is exact only while each scope family is written on one lane, and every write
of a lane whose dead writes must stay out is begun withheld (reports' design-dead-write-rows-stay-out.md, "The exact
rule with two lanes", facts F1 and F2). The declaration makes the platform hold both: a touch on a lane of a scope
another lane owns is refused, a begin of a must-withhold lane not withheld is refused, and a mark an older writer left
on a lane that does not own its scope (an old pod's AP-lane mark of an ``lsf:`` scope, met during a rolling upgrade) is
withheld at its own write's version by any commit of that lane, an abandon included, never moved as if committed.

Run against a real table (:mod:`scope_epochs_db`: DuckDB, its transactions), as the lanes' tests are.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled, committed_bounds
from threetears.core.collections.scope_epochs import (
    EpochSnapshot,
    LaneOwnership,
    LaneOwnershipError,
    ScopeEpochs,
    WriterLease,
)

from packages.core.tests.unit.collections.scope_epochs_db import EpochsCollection, EpochsDb

AP = "ap"
LSF = "lsf"
IL = "lsf:state:IL"
GA = "lsf:state:GA"
RESULTS = "state:IL"

#: reports' declaration: the forecast's scopes are the LSF lane's, and every LSF write begins withheld
OWNS = LaneOwnership(families={LSF: ("lsf:", "keep:")}, withheld=frozenset({LSF}))


class _Lease:
    """a lease factory whose keys are held or free as a test says."""

    def __init__(self) -> None:
        self.held_keys: set[str] = {"ap-writer", "lsf-writer"}

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


def _writers(lease: _Lease) -> dict[str, WriterLease]:
    return {AP: WriterLease(lease, "ap-writer"), LSF: WriterLease(lease, "lsf-writer")}  # type: ignore[arg-type]


def _epochs(
    db: EpochsDb,
    *,
    lanes: Iterable[str] = (AP, LSF),
    lease: _Lease | None = None,
    owns: LaneOwnership | None = None,
) -> ScopeEpochs:
    kwargs: dict[str, Any] = {} if owns is None else {"owns": owns}
    if lease is not None:
        kwargs["writers"] = _writers(lease)
    return ScopeEpochs(EpochsCollection(db), lanes=tuple(lanes), **kwargs)  # type: ignore[arg-type]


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
    db: EpochsDb,
    epochs: ScopeEpochs,
    version: int,
    lane: str | None,
    *,
    scopes: Iterable[str] = (),
    release_from: Iterable[str] = (),
) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.commit(version, scopes, conn=conn, lane=lane, release_from=release_from)
    raise AssertionError("the caller's transaction swallowed what commit raised")


def _bound(snapshot: EpochSnapshot, scope: str) -> int | None:
    """the scope's committed bound as a reader judges it (``committed_bounds``), from the record as read."""
    stamp = Unsettled(
        "read",
        epochs=snapshot.epochs,
        pending=snapshot.pending,
        version=snapshot.version,
        holders=snapshot.holders,
        lane_epochs=snapshot.lane_epochs,
        writes=snapshot.writes,
        laned=bool(snapshot.lanes),
        withheld=snapshot.withheld,
    )
    bounds = committed_bounds(stamp).to_pylist()
    return next((row["bound"] for row in bounds if row["scope"] == scope), snapshot.epoch(scope))


async def _never_counts(db: EpochsDb, dead: int, *, settled: int) -> EpochSnapshot:
    """the dead write's rows of :data:`IL` count for no reader: the scope's epoch has not passed it, and its bound is
    below it (or no version applies)."""
    snapshot = await _epochs(db, lanes=()).snapshot()
    assert snapshot.epoch(IL) == settled, f"{IL}'s epoch moved past the dead write {dead}: its rows would count"
    bound = _bound(snapshot, IL)
    assert bound is None or bound < dead, f"{IL}'s committed bound {bound} lets the dead write {dead} count"
    assert IL in snapshot.pending, f"{IL} is held by no row: a reader would take its epoch as committed"
    mark = snapshot.holders.get(f"*lane:{AP}|{IL}")
    assert mark in (dead, -dead), f"the old pod's mark of {IL} holds {mark}, not its own write {dead}"
    return snapshot


async def _old_pod_dies_on_ap(db: EpochsDb, lease: _Lease) -> tuple[int, int]:
    """the forecast's IL committed on its own lane, then an old pod (no declaration: the release before this one)
    begins an AP write that touches IL and the results' IL, and dies mid-write, its lease never let go (the next
    holding takes the same key). The settled epoch of IL, and the dead write's version."""
    first = _epochs(db, lease=lease, owns=OWNS)
    version = await _begin(db, first, LSF, withheld=True)
    await _write(db, first, version, [IL, GA], LSF)
    settled = await _commit(db, first, version, LSF)
    old = _epochs(db, lease=lease)
    dead = await _begin(db, old, AP)
    await _write(db, old, dead, [IL, RESULTS], AP)
    return settled, dead


# -- 1. the declaration ----------------------------------------------------------------------------------------------


async def test_a_touch_on_a_lane_of_a_scope_another_lane_owns_is_refused_naming_both() -> None:
    """Flips if a lane may touch a scope whose family another lane owns (F1 a convention, not a contract), or if the
    refusal sends anything first."""
    db = EpochsDb()
    epochs = _epochs(db, owns=OWNS)
    version = await _begin(db, epochs, AP)
    before = len(db.sent)
    with pytest.raises(LaneOwnershipError) as refused:
        await _write(db, epochs, version, [RESULTS, IL], AP)
    assert refused.value.lane == AP and refused.value.scope == IL and refused.value.owner == LSF
    assert AP in str(refused.value) and IL in str(refused.value) and LSF in str(refused.value)
    assert [sql for _, sql, _ in db.statements(before)] == [], "the refusal sent a statement"
    # the lane's own scopes, and a scope no lane owns, are touched as ever
    await _write(db, epochs, version, [RESULTS], AP)
    lsf = await _begin(db, epochs, LSF, withheld=True)
    await _write(db, epochs, lsf, [IL, "state:TX"], LSF)


async def test_a_commit_naming_a_scope_another_lane_owns_is_refused() -> None:
    """Flips if a commit's own scopes (marked as a touch marks them) escape the declaration."""
    db = EpochsDb()
    epochs = _epochs(db, owns=OWNS)
    version = await _begin(db, epochs, AP)
    with pytest.raises(LaneOwnershipError, match=IL):
        await _commit(db, epochs, version, AP, scopes=[IL])


async def test_the_default_lane_may_not_touch_an_owned_family() -> None:
    """Flips if a write of the default lane touches a scope a declared lane owns."""
    db = EpochsDb()
    epochs = _epochs(db, owns=OWNS)
    version = await _begin(db, epochs, None)
    with pytest.raises(LaneOwnershipError, match="keep:state:IL"):
        await _write(db, epochs, version, ["keep:state:IL"], None)


async def test_a_begin_of_a_must_withhold_lane_not_withheld_is_refused() -> None:
    """Flips if a write of a lane declared to begin withheld may begin without it (F2 a convention, not a contract)."""
    db = EpochsDb()
    epochs = _epochs(db, owns=OWNS)
    before = len(db.sent)
    with pytest.raises(LaneOwnershipError, match=LSF) as refused:
        await _begin(db, epochs, LSF)
    assert refused.value.lane == LSF and refused.value.scope is None
    assert db.statements(before) == [], "the refusal sent a statement"
    await _begin(db, epochs, LSF, withheld=True)
    await _begin(db, epochs, AP)


def test_a_declaration_is_refused_when_two_lanes_claim_one_family_or_a_name_is_not_a_lane_s() -> None:
    """Flips if a scope could be owned by two lanes, or a declaration names what cannot be a lane or a scope."""
    with pytest.raises(ValueError, match="both"):
        LaneOwnership(families={LSF: ("lsf:",), AP: ("lsf:state:",)})
    with pytest.raises(ValueError, match="lane"):
        LaneOwnership(families={"LSF!": ("lsf:",)})
    with pytest.raises(ValueError, match="prefix"):
        LaneOwnership(families={LSF: ("",)})
    with pytest.raises(ValueError, match="prefix"):
        LaneOwnership(families={LSF: ("*lane:",)})
    with pytest.raises(ValueError, match="lane"):
        LaneOwnership(families={}, withheld=frozenset({"Bad Name"}))
    assert OWNS.owner(IL) == LSF and OWNS.owner("keep:x") == LSF and OWNS.owner(RESULTS) is None


async def _today(db: EpochsDb, epochs: ScopeEpochs, lease: _Lease) -> None:
    """a run every writer makes today: both lanes, a scope of each family on its own lane, a withhold, an abandon."""
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF, withheld=True)
    await _write(db, epochs, ap, [RESULTS, "state:TX"], AP)
    await _write(db, epochs, lsf, [IL, GA], LSF)
    await _commit(db, epochs, ap, AP)
    await _commit(db, epochs, lsf, LSF)
    dead = await _begin(db, epochs, AP)
    await _write(db, epochs, dead, ["state:GA"], AP)
    lease.held_keys.clear()
    await _epochs(db, lanes=(), lease=lease).settled()


async def test_undeclared_is_exactly_today_and_a_declaration_with_nothing_to_refuse_sends_the_same_statements() -> None:
    """Flips if a writer declaring nothing sends anything other than it did, or if the declaration reads anything (it is
    a pure in-memory check): the same run, with and without it, sends the same statements and leaves the same rows."""
    runs: list[tuple[list[tuple[str, tuple[Any, ...]]], dict[str, dict[str, Any]]]] = []
    for owns in (None, OWNS):
        db, lease = EpochsDb(), _Lease()
        await _today(db, _epochs(db, lease=lease, owns=owns), lease)
        rows = {scope: {k: v for k, v in row.items() if not k.startswith("date_")} for scope, row in db.rows().items()}
        runs.append(([(sql, params) for _, sql, params in db.sent], rows))
    assert runs[0] == runs[1]


async def test_undeclared_an_old_writer_s_mark_of_any_scope_moves_with_its_lane_s_commit_as_today() -> None:
    """Flips if the takeover rule below reaches a writer that declares nothing: undeclared, an AP-lane mark of an
    ``lsf:`` scope still moves at the AP lane's next commit, as it always did."""
    db, lease = EpochsDb(), _Lease()
    _, dead = await _old_pod_dies_on_ap(db, lease)
    await _begin(db, _epochs(db, lease=lease), AP)
    snapshot = await _epochs(db, lanes=()).snapshot()
    assert snapshot.epoch(IL) >= dead and IL not in snapshot.pending


# -- 2. the takeover: an old pod's AP-lane mark of a scope the LSF lane owns ------------------------------------------


@pytest.mark.parametrize("first", [AP, LSF])
async def test_a_new_holding_s_begins_in_either_order_never_let_the_dead_write_s_owned_elsewhere_rows_count(
    first: str,
) -> None:
    """Flips if a new holding's begin on either lane, then the other's, lets an old pod's dead AP-lane write count for
    an ``lsf:`` scope: the AP begin's abandon commits what it left, which today moves its mark of IL to its version."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, lease=lease, owns=OWNS)
    order = [AP, LSF] if first == AP else [LSF, AP]
    begun: dict[str, int] = {}
    for lane in order:
        begun[lane] = await _begin(db, new, lane, withheld=lane == LSF)
        await _never_counts(db, dead, settled=settled)
    # each write goes on and commits; neither touches IL
    await _write(db, new, begun[AP], ["state:TX"], AP)
    await _write(db, new, begun[LSF], [GA], LSF)
    for lane in order:
        await _commit(db, new, begun[lane], lane, release_from=(AP,) if lane == LSF else ())
        snapshot = await _never_counts(db, dead, settled=settled)
    # the results' IL is the AP lane's own: the abandon moved it, as it always did
    assert snapshot.epoch(RESULTS) >= dead
    assert snapshot.holders[f"*lane:{AP}|{IL}"] == -dead, "the old mark is not withheld at its own write's version"


async def test_with_this_holding_s_own_write_open_the_abandon_still_withholds_the_old_mark() -> None:
    """Flips if the abandon a new holding's AP begin makes, while its own LSF write is open, moves the old mark."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, lease=lease, owns=OWNS)
    lsf = await _begin(db, new, LSF, withheld=True)
    await _write(db, new, lsf, [GA], LSF)
    ap = await _begin(db, new, AP)
    await _never_counts(db, dead, settled=settled)
    await _write(db, new, ap, ["state:TX"], AP)
    await _commit(db, new, ap, AP)
    await _never_counts(db, dead, settled=settled)
    await _commit(db, new, lsf, LSF, release_from=(AP,))
    await _never_counts(db, dead, settled=settled)


async def test_a_reader_s_abandon_withholds_the_old_mark() -> None:
    """Flips if a reader declaring the families, abandoning the old pod's write once its lease is free, moves its mark
    of a scope the AP lane does not own."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    lease.held_keys.clear()
    reader = _epochs(db, lanes=(), lease=lease, owns=OWNS)
    assert not isinstance(await reader.settled(), Unsettled), "the dead write was not abandoned"
    await _never_counts(db, dead, settled=settled)


async def test_a_supersede_then_a_commit_withholds_the_old_mark_at_the_dead_write_s_version() -> None:
    """Flips if, with no lease given (a begin supersedes rather than abandons), the lane's next commit moves the old
    write's mark, or withholds it at its own version (above the dead write's: the bound would let it count)."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, owns=OWNS)
    ap = await _begin(db, new, AP)
    await _write(db, new, ap, ["state:TX"], AP)
    await _commit(db, new, ap, AP)
    snapshot = await _never_counts(db, dead, settled=settled)
    assert snapshot.holders[f"*lane:{AP}|{IL}"] == -dead


async def test_a_late_load_of_the_dead_write_re_marking_its_mark_is_withheld_again_by_the_next_commit() -> None:
    """Flips if a load of the old pod's write landing after the abandon (its touch has no fence) puts the mark back to
    pending and the lane's next commit then moves it."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, lease=lease, owns=OWNS)
    ap = await _begin(db, new, AP)
    conn = db.connection()
    async with CallerTransaction(conn):
        await conn.execute(
            'UPDATE "scope_epochs" SET pending = $1, date_updated = now() WHERE scope = $2', dead, f"*lane:{AP}|{IL}"
        )
    await _commit(db, new, ap, AP)
    await _never_counts(db, dead, settled=settled)


async def test_the_owning_lane_s_rescue_releases_the_old_mark_and_release_from_keeps_working() -> None:
    """Flips if the owning lane's withheld begin, touch of IL and commit naming the old lane (the rescue) leaves IL
    withheld, or if ``release_from`` stops releasing the old lane's withheld marks."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, lease=lease, owns=OWNS)
    ap = await _begin(db, new, AP)
    await _commit(db, new, ap, AP)
    await _never_counts(db, dead, settled=settled)

    rescue = await _begin(db, new, LSF, withheld=True)
    await _write(db, new, rescue, [IL], LSF)
    epoch = await _commit(db, new, rescue, LSF, release_from=(AP,))

    snapshot = await _epochs(db, lanes=()).snapshot()
    assert snapshot.epoch(IL) == epoch > dead
    assert IL not in snapshot.pending and IL not in snapshot.withheld
    assert not [key for key in snapshot.holders if key.endswith(f"|{IL}")], "a mark of IL is still held"


# -- 3. the reads: the commit's read is its lane's pending marks, never the table ------------------------------------


async def test_a_commit_of_five_scopes_reads_its_lane_s_pending_marks_alone_at_a_night_of_3000_scopes() -> None:
    """Flips if the takeover rule adds a read, or a commit reads rows beyond its lane's pending marks: at a night of
    3,000 committed scopes with two old marks withheld, a commit of five changed scopes reads its five marks and the two
    old ones (the lane's pending marks, through the pending index), plus its fence's one row, nothing more."""
    db, lease = EpochsDb(), _Lease()
    settled, dead = await _old_pod_dies_on_ap(db, lease)
    new = _epochs(db, lease=lease, owns=OWNS)
    night = [f"state:{index:04d}" for index in range(3000)]
    version = await _begin(db, new, AP)
    for start in range(0, len(night), 500):
        await _write(db, new, version, night[start : start + 500], AP)
    await _commit(db, new, version, AP)
    snapshot = await _never_counts(db, dead, settled=settled)
    assert len(snapshot.epochs) > 3000

    changed = night[:5]
    version = await _begin(db, new, AP)
    await _write(db, new, version, changed, AP)
    before = len(db.sent)
    await _commit(db, new, version, AP)
    reads = [
        (sql, rows)
        for (_, sql, _), rows in zip(db.statements(before), db.answered[before:], strict=True)
        if sql.lstrip().upper().startswith(("SELECT", "(SELECT", "WITH"))
    ]
    assert len(reads) == 1, f"the commit read {len(reads)} times: {[sql for sql, _ in reads]}"
    sql, rows = reads[0]
    assert '"pending" IS NOT NULL' in sql and 'COLLATE "C"' in sql, "the read is not the lane's pending range"
    # the five marks and the old pod's withheld mark of IL; its mark of the results' IL moved at the abandon
    assert rows == 6, f"the commit read {rows} rows for five changed scopes"
    await _never_counts(db, dead, settled=settled)
