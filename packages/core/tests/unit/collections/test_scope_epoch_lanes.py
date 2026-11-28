"""Writer lanes (``ScopeEpochs``' "Lanes"; Pace 2026-11-28): two kinds of write by one writer, each with its own write in
progress on the one version sequence, each committing on its own.

Run against a real table (:mod:`scope_epochs_db`: DuckDB, its transactions, and the row locks PostgreSQL would take,
judged by key), so a lane that would wait on the other's lock fails here as it would stall in L3:

- each lane's commit moves exactly the scopes it touched; the other's stay pending, unmoved;
- a lane's ``begin`` never fences the other: neither its open data transactions nor its write in progress;
- a lane's ``begin`` supersedes only its own lane's write;
- readers never see a lane's pending scopes as committed, and a scope held by a lane keeps its last committed epoch;
- versions and commit epochs strictly increase across lanes, and every scope's epoch only moves forward;
- a lane whose writer is gone is abandoned alone: the other lane's write stands;
- every interleaving is read by its change alone: one statement a read, sized to the change, never the table whole
  but the first read (a cold start), never a scope read again by key;
- the default lane is today's: its statements name no lane and no ``issued``, on a table with or without the column;
- the migration: ``issued`` is declared nullable (expand), a lane on a table without it is refused with how to fix it,
  and dropping it leaves the default lane as it was.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any

import pytest

from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.complete_copy import Unsettled
from threetears.core.collections.scope_epochs import (
    WHOLE,
    EpochRecordBusyError,
    EpochSnapshot,
    ScopeEpochs,
    WriterLease,
    changed_scopes,
    scope_epochs_schema,
)

from packages.core.tests.unit.collections.scope_epochs_db import (
    TABLE,
    Conn,
    EpochsCollection,
    EpochsDb,
    WouldWaitError,
)

AP = "ap"
LSF = "lsf"


def lane_record(lane: str) -> str:
    """a lane's record, as the module's "Lanes" names it."""
    return f"*lane:{lane}"


def lane_mark(lane: str, scope: str) -> str:
    """a lane's mark of a scope, as the module's "Lanes" names it."""
    return f"*lane:{lane}|{scope}"


def _epochs(db: EpochsDb, *, lanes: Iterable[str] = (AP, LSF), **kwargs: Any) -> ScopeEpochs:
    return ScopeEpochs(EpochsCollection(db), lanes=tuple(lanes), **kwargs)  # type: ignore[arg-type]


async def _begin(db: EpochsDb, epochs: ScopeEpochs, lane: str | None) -> int:
    conn = db.connection()
    async with CallerTransaction(conn):
        return await epochs.begin(conn=conn, lane=lane)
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


@asynccontextmanager
async def _open_write(
    db: EpochsDb, epochs: ScopeEpochs, version: int, scopes: Iterable[str], lane: str | None
) -> AsyncIterator[Conn]:
    """a lane's data transaction touched and held open: its locks held until the block ends."""
    async with AsyncExitStack() as stack:
        conn = db.connection()
        await stack.enter_async_context(CallerTransaction(conn))
        await epochs.touch(version, scopes, conn=conn, lane=lane)
        yield conn


class _Reads:
    """a reader's reads, counted by the statements each sends: a read of a change is one statement, so a whole read
    (the writer's record, then the table a page at a time) or scopes read again by key would send more."""

    def __init__(self, db: EpochsDb, reader: ScopeEpochs) -> None:
        self.db = db
        self.reader = reader

    async def read(self) -> tuple[EpochSnapshot, int]:
        """a snapshot, and the statements it sent."""
        before = len(self.db.sent)
        snapshot = await self.reader.snapshot()
        return snapshot, len(self.db.statements(before))

    async def settled(self) -> tuple[EpochSnapshot | Unsettled, int]:
        """the reader's settle, and the statements it read outside any transaction (its reads of the epochs; an
        abandon's own transaction is apart)."""
        before = len(self.db.sent)
        settled = await self.reader.settled()
        return settled, sum(1 for conn, _, _ in self.db.statements(before) if conn == 0)


# -- each lane's commit moves exactly its own scopes ----------------------------------------------------------------


async def test_two_lanes_interleaved_each_commit_moves_exactly_its_own_scopes() -> None:
    """Flips if a lane's commit moves a scope the other lane touched, or leaves one of its own unmoved."""
    db = EpochsDb()
    epochs = _epochs(db)
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, ap, ["state:VA", "race:va-gov"], AP)
    await _write(db, epochs, lsf, ["lsf:state:VA"], LSF)
    await _write(db, epochs, ap, ["state:GA"], AP)

    first = await _commit(db, epochs, ap, AP)
    snapshot = await epochs.snapshot()
    assert {scope: snapshot.epoch(scope) for scope in ("state:VA", "race:va-gov", "state:GA")} == dict.fromkeys(
        ("state:VA", "race:va-gov", "state:GA"), first
    )
    assert snapshot.epoch("lsf:state:VA") == 0, "the AP commit moved a scope only the LSF lane touched"
    assert snapshot.pending == {"lsf:state:VA"}
    assert snapshot.writing == lsf and isinstance(await epochs.settled(), Unsettled)

    second = await _commit(db, epochs, lsf, LSF)
    snapshot = await epochs.snapshot()
    assert second > first and snapshot.version == second
    assert snapshot.epoch("lsf:state:VA") == second and snapshot.epoch("state:VA") == first
    assert snapshot.pending == frozenset() and snapshot.writing is None
    assert await epochs.settled() == snapshot


async def test_a_scope_both_lanes_touch_moves_with_each_commit_and_stays_held_while_the_other_writes() -> None:
    """Flips if one lane's commit releases a scope the other lane still writes, or moves it backwards later."""
    db = EpochsDb()
    epochs = _epochs(db)
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, ap, ["state:VA"], AP)
    await _write(db, epochs, lsf, ["state:VA"], LSF)

    first = await _commit(db, epochs, ap, AP)
    held = await epochs.settled()
    assert isinstance(held, Unsettled) and "state:VA" in held.pending, "a scope the LSF lane writes was released"
    second = await _commit(db, epochs, lsf, LSF)
    snapshot = await epochs.snapshot()
    assert second > first and snapshot.epoch("state:VA") == second and snapshot.previous["state:VA"] == first
    assert snapshot.pending == frozenset()


# -- a lane never fences the other --------------------------------------------------------------------------------


async def test_a_lane_s_begin_touch_and_commit_never_wait_on_the_other_lane_s_open_data_transaction() -> None:
    """Flips if the AP lane waits on (or is refused by) the LSF lane's data transaction still open: the 60 s an AP
    upload waited for an LSF load's commit (local replay, 2026-11-28)."""
    db = EpochsDb()
    epochs = _epochs(db)
    lsf = await _begin(db, epochs, LSF)
    async with _open_write(db, epochs, lsf, ["lsf:state:TX"], LSF):
        ap = await _begin(db, epochs, AP)
        await _write(db, epochs, ap, ["state:TX"], AP)
        committed = await _commit(db, epochs, ap, AP)
        assert (await epochs.snapshot()).epoch("state:TX") == committed
    assert await _commit(db, epochs, lsf, LSF) > committed


async def test_the_default_lane_still_fences_its_own_begin_on_its_open_data_transaction() -> None:
    """Flips if lanes loosen the default lane's fence: a begin behind its open data transaction is refused at once."""
    db = EpochsDb()
    epochs = _epochs(db, lanes=())
    version = await _begin(db, epochs, None)
    async with _open_write(db, epochs, version, ["state:VA"], None):
        with pytest.raises(EpochRecordBusyError):
            await _begin(db, epochs, None)


async def test_a_lane_s_begin_refuses_behind_its_own_open_data_transaction() -> None:
    """Flips if a lane's fence is lost: its begin behind its own open data transaction is refused at once."""
    db = EpochsDb()
    epochs = _epochs(db)
    version = await _begin(db, epochs, LSF)
    async with _open_write(db, epochs, version, ["lsf:state:VA"], LSF):
        with pytest.raises(EpochRecordBusyError):
            await _begin(db, epochs, LSF)
        await _begin(db, epochs, AP)


async def test_a_lane_s_begin_supersedes_only_its_own_lane() -> None:
    """Flips if a lane's begin supersedes the other lane's write, or leaves its own earlier write able to commit."""
    db = EpochsDb()
    epochs = _epochs(db)
    old = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    new = await _begin(db, epochs, AP)
    with pytest.raises(ValueError, match="no longer in progress"):
        await _write(db, epochs, old, ["state:VA"], AP)
    with pytest.raises(ValueError, match="not the write in progress"):
        await _commit(db, epochs, old, AP)
    await _write(db, epochs, lsf, ["lsf:state:VA"], LSF)
    await _write(db, epochs, new, ["state:VA"], AP)
    assert await _commit(db, epochs, lsf, LSF) < await _commit(db, epochs, new, AP)


# -- readers -------------------------------------------------------------------------------------------------------


async def test_readers_never_see_a_lane_s_pending_scopes_as_committed() -> None:
    """Flips if a reader takes a scope a lane holds as settled, or loses its last committed epoch while held."""
    db = EpochsDb()
    epochs = _epochs(db)
    reader = _epochs(db, lanes=())
    ap = await _begin(db, epochs, AP)
    await _write(db, epochs, ap, ["state:VA"], AP)
    settled = await _commit(db, epochs, ap, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, lsf, ["state:VA", "lsf:state:VA"], LSF)

    held = await reader.settled()
    assert isinstance(held, Unsettled)
    assert held.pending == {"state:VA", "lsf:state:VA"} and held.epochs is not None
    assert held.epochs["state:VA"] == settled, "a held scope lost its last committed epoch"
    assert "lsf:state:VA" not in held.epochs
    assert not any(scope.startswith("*") for scope in held.pending), "a lane's own row was read as a scope"


async def test_a_lane_s_withheld_scope_stays_pending_until_its_lane_commits_it() -> None:
    """Flips if a lane's withhold moves the scope, or a withheld scope is not reported withheld."""
    db = EpochsDb()
    epochs = _epochs(db)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, lsf, ["lsf:state:VA", "lsf:state:GA"], LSF)
    await _commit(db, epochs, lsf, LSF, withheld=["lsf:state:GA"])
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("lsf:state:GA") == 0 and snapshot.withheld == {"lsf:state:GA"}
    again = await _begin(db, epochs, LSF)
    await _write(db, epochs, again, ["lsf:state:GA"], LSF)
    committed = await _commit(db, epochs, again, LSF)
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("lsf:state:GA") == committed and snapshot.withheld == frozenset()


# -- versions ----------------------------------------------------------------------------------------------------


async def test_versions_and_commit_epochs_strictly_increase_across_lanes() -> None:
    """Flips if two writes share a version, a commit epoch repeats or goes back, or a scope's epoch goes back."""
    db = EpochsDb()
    epochs = _epochs(db)
    begun: list[int] = []
    committed: list[int] = []
    seen: dict[str, int] = {}
    # every order of two lanes' begins and commits, back to back
    for first, second, commits in [
        (AP, LSF, (AP, LSF)),
        (AP, LSF, (LSF, AP)),
        (LSF, AP, (AP, LSF)),
        (LSF, AP, (LSF, AP)),
    ]:
        versions = {first: await _begin(db, epochs, first)}
        versions[second] = await _begin(db, epochs, second)
        begun.extend(versions[lane] for lane in (first, second))
        for lane in (first, second):
            await _write(db, epochs, versions[lane], [f"{lane}:state:VA", "state:VA"], lane)
        for lane in commits:
            committed.append(await _commit(db, epochs, versions[lane], lane))
            snapshot = await epochs.snapshot()
            assert snapshot.version == committed[-1]
            for scope, epoch in snapshot.epochs.items():
                assert epoch >= seen.get(scope, 0), f"{scope} went back from {seen[scope]} to {epoch}"
                seen[scope] = epoch
    assert begun == sorted(set(begun)), f"versions began out of order or twice: {begun}"
    assert committed == sorted(set(committed)), f"commit epochs out of order or twice: {committed}"


async def test_a_commit_with_no_other_begin_since_keeps_its_own_version() -> None:
    """Flips if a lane alone takes a commit epoch other than its version (the default lane's contract, kept)."""
    db = EpochsDb()
    epochs = _epochs(db)
    version = await _begin(db, epochs, AP)
    await _write(db, epochs, version, ["state:VA"], AP)
    assert await _commit(db, epochs, version, AP) == version
    version = await _begin(db, epochs, None)
    await _write(db, epochs, version, ["state:GA"], None)
    assert await _commit(db, epochs, version, None) == version


async def test_in_flight_from_is_the_oldest_lane_write_this_process_has_open() -> None:
    """Flips if the oldest open write is lost when a younger lane commits: a full would claim its delta files."""
    db = EpochsDb()
    epochs = _epochs(db)
    assert epochs.in_flight_from is None
    lsf = await _begin(db, epochs, LSF)
    ap = await _begin(db, epochs, AP)
    assert epochs.in_flight_from == lsf
    await _commit(db, epochs, ap, AP)
    assert epochs.in_flight_from == lsf
    await _commit(db, epochs, lsf, LSF)
    assert epochs.in_flight_from is None


# -- abandon -----------------------------------------------------------------------------------------------------


class _Lease:
    """a lease factory whose keys are held or free as a test says."""

    def __init__(self, held: Iterable[str]) -> None:
        self.held_keys = set(held)

    async def held(self, key: str) -> str | None:
        return "pod-a" if key in self.held_keys else None


async def test_abandon_of_one_lane_leaves_the_other_lane_s_write_intact() -> None:
    """Flips if a reader abandoning a dead lane's write moves the live lane's scopes, or ends its write."""
    db = EpochsDb()
    lease = _Lease(held={"ap-writer"})
    writers = {AP: WriterLease(lease, "ap-writer"), LSF: WriterLease(lease, "lsf-writer")}  # type: ignore[arg-type]
    epochs = _epochs(db, writers=writers)
    reader = _epochs(db, lanes=(), writers=writers)
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, ap, ["state:VA"], AP)
    await _write(db, epochs, lsf, ["lsf:state:VA"], LSF)

    settled = await reader.settled()
    assert isinstance(settled, Unsettled) and settled.pending == {"state:VA"}, "the LSF lane was not abandoned"
    snapshot = await reader.snapshot()
    assert snapshot.epoch("lsf:state:VA") > 0 and snapshot.epoch("state:VA") == 0
    assert snapshot.writing == ap
    with pytest.raises(ValueError, match="not the write in progress"):
        await _commit(db, epochs, lsf, LSF)
    assert await _commit(db, epochs, ap, AP) > snapshot.epoch("lsf:state:VA")


# -- every interleaving read by its change alone --------------------------------------------------------------


async def test_every_interleaving_is_read_by_its_change_never_whole() -> None:
    """Flips if any interleaving of two lanes sends a reader to a whole read (beyond its first), a read of scopes again
    by key, or more than one statement a read. The table holds many settled scopes; each read answers the change."""
    db = EpochsDb()
    epochs = _epochs(db)
    # a night's settled scopes, written by the default lane before the lanes begin
    version = await _begin(db, epochs, None)
    await _write(db, epochs, version, [f"race:{n}" for n in range(300)], None)
    await _commit(db, epochs, version, None)
    reads = _Reads(db, _epochs(db, lanes=()))
    _, first = await reads.read()
    assert first > 1, "the first read is a cold start: the record, then the table"

    async def one_statement() -> EpochSnapshot:
        snapshot, statements = await reads.read()
        assert statements == 1, f"a read of a change sent {statements} statements"
        return snapshot

    # LSF commits mid-AP write
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, ap, ["state:VA"], AP)
    await _write(db, epochs, lsf, ["lsf:state:VA"], LSF)
    assert (await one_statement()).pending == {"state:VA", "lsf:state:VA"}
    await _commit(db, epochs, lsf, LSF)
    between = await one_statement()
    assert between.pending == {"state:VA"} and between.epoch("lsf:state:VA") == lsf
    # AP commits mid-LSF write
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, lsf, ["lsf:state:GA"], LSF)
    committed = await _commit(db, epochs, ap, AP)
    snapshot = await one_statement()
    assert snapshot.epoch("state:VA") == committed and snapshot.pending == {"lsf:state:GA"}
    # a follower catching up across two lanes' commits at once
    ap = await _begin(db, epochs, AP)
    await _write(db, epochs, ap, ["state:NC"], AP)
    await _commit(db, epochs, lsf, LSF)
    last = await _commit(db, epochs, ap, AP)
    snapshot = await one_statement()
    assert snapshot.version == last and snapshot.pending == frozenset() and snapshot.writing is None
    assert snapshot.epoch("lsf:state:GA") < last == snapshot.epoch("state:NC")
    # one lane abandoned while the other writes
    lease = _Lease(held={"ap-writer"})
    writers = {AP: WriterLease(lease, "ap-writer"), LSF: WriterLease(lease, "lsf-writer")}  # type: ignore[arg-type]
    abandoning = _Reads(db, _epochs(db, lanes=(), writers=writers))
    await abandoning.read()
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    await _write(db, epochs, ap, ["state:OH"], AP)
    await _write(db, epochs, lsf, ["lsf:state:OH"], LSF)
    settled, statements = await abandoning.settled()
    assert isinstance(settled, Unsettled) and settled.pending == {"state:OH"}
    assert statements == 2, f"an abandon's settle read {statements} statements: its change before and after"
    assert len(snapshot.epochs) >= 300


# -- the default lane is today's ---------------------------------------------------------------------------------


@pytest.mark.parametrize("issued", [True, False])
async def test_the_default_lane_names_no_lane_and_no_issued(issued: bool) -> None:
    """Flips if a writer declaring no lane sends a statement naming a lane or ``issued``, or needs the column."""
    db = EpochsDb(issued=issued)
    epochs = _epochs(db, lanes=())
    version = await _begin(db, epochs, None)
    await _write(db, epochs, version, ["state:VA"], None)
    assert await _commit(db, epochs, version, None) == version
    snapshot = await epochs.snapshot()
    assert snapshot.epoch("state:VA") == version and snapshot.writing is None
    for _, sql, params in db.sent:
        assert "issued" not in sql, sql
        assert not any(isinstance(p, str) and p.startswith("*lane:") for p in params), params
    assert set(db.rows()) == {WHOLE, "state:VA"}


async def test_a_lane_needs_declaring() -> None:
    """Flips if a writer begins a lane it never declared (a typo would begin a lane nobody commits)."""
    db = EpochsDb()
    with pytest.raises(ValueError, match="declared"):
        await _begin(db, _epochs(db, lanes=(AP,)), LSF)
    with pytest.raises(ValueError, match="lane"):
        _epochs(db, lanes=("AP|x",))


async def test_a_scope_may_not_name_a_lane_s_row() -> None:
    """Flips if a caller's scope could collide with a lane's record or marks."""
    db = EpochsDb()
    epochs = _epochs(db)
    version = await _begin(db, epochs, AP)
    with pytest.raises(ValueError, match="reserved"):
        await _write(db, epochs, version, [lane_record(LSF)], AP)


# -- the migration ---------------------------------------------------------------------------------------------


def test_the_schema_declares_issued_nullable_the_expand_step() -> None:
    """Flips if ``issued`` is dropped from the declaration, or declared NOT NULL (a lockstep migration)."""
    [column] = [column for column in scope_epochs_schema().columns if column.name == "issued"]
    assert column.nullable, "issued must be nullable: an old table's rows hold none, and old writers write none"


async def test_a_lane_on_a_table_without_issued_is_refused_with_how_to_fix_it() -> None:
    """Flips if a lane begins on a table the migration has not reached, or the refusal does not say how to fix it."""
    db = EpochsDb(issued=False)
    with pytest.raises(RuntimeError, match="no column issued") as raised:
        await _begin(db, _epochs(db), AP)
    assert "scope_epochs_schema" in str(raised.value)


async def test_migration_up_then_down_keeps_the_default_lane_working() -> None:
    """Flips if the lanes' column breaks the default lane on either side of the migration."""
    db = EpochsDb(issued=False)
    plain = _epochs(db, lanes=())
    version = await _begin(db, plain, None)
    await _write(db, plain, version, ["state:VA"], None)
    await _commit(db, plain, version, None)
    db.add_issued()
    epochs = _epochs(db)
    ap = await _begin(db, epochs, AP)
    await _write(db, epochs, ap, ["state:VA"], AP)
    assert await _commit(db, epochs, ap, AP) > version
    db.drop_issued()
    again = await _begin(db, plain, None)
    await _write(db, plain, again, ["state:GA"], None)
    assert await _commit(db, plain, again, None) == again > ap


# -- the restore and a lane's stamps ---------------------------------------------------------------------------


async def test_a_lane_transaction_s_stamps_land_on_its_marks_never_on_the_shared_scope_rows() -> None:
    """Flips if a lane's data transaction raises ``last_epoch`` on a shared scope row (whose lock the other lane's
    commit would then wait on), or the restore loses the scope its marks name."""
    db = EpochsDb()
    epochs = _epochs(db)
    version = await _begin(db, epochs, LSF)
    conn = db.connection()
    async with CallerTransaction(conn) as transaction:
        await epochs.touch(version, ["lsf:state:VA"], conn=conn, lane=LSF)
        transaction.touch_scopes(TABLE, ["lsf:state:GA"])  # the store's, from the rows it sent
        transaction.row_epoch("results")
    rows = db.rows()
    assert rows[lane_mark(LSF, "lsf:state:VA")]["last_epoch"] is not None
    assert rows[lane_mark(LSF, "lsf:state:GA")]["last_epoch"] is not None
    assert "lsf:state:VA" not in rows or rows["lsf:state:VA"]["last_epoch"] is None
    found = await changed_scopes(db.pool, "main", TABLE, 0)
    assert found == ["lsf:state:GA", "lsf:state:VA"], found


async def test_one_transaction_takes_one_lane() -> None:
    """Flips if a transaction's data writes take turns in two lanes: its stamps would land on one lane's marks."""
    db = EpochsDb()
    epochs = _epochs(db)
    ap = await _begin(db, epochs, AP)
    lsf = await _begin(db, epochs, LSF)
    conn = db.connection()
    with pytest.raises(ValueError, match="lane"):
        async with CallerTransaction(conn):
            await epochs.touch(ap, ["state:VA"], conn=conn, lane=AP)
            await epochs.touch(lsf, ["lsf:state:VA"], conn=conn, lane=LSF)


def test_would_wait_is_the_test_database_s_own() -> None:
    """the lock judge is this module's: a sanity check that it is importable and an AssertionError."""
    assert issubclass(WouldWaitError, AssertionError)


def test_the_test_database_orders_scopes_linguistically_as_postgresql_does() -> None:
    """Flips if the test table's scopes lose their linguistic collation: PostgreSQL's default (``en_US.utf8``) reads
    ``'*lane:ap|state:TX' < '*lane:ap}'`` false, so a lane's marks read by bare bounds were none there while every test
    here passed in code-point order (2026-11-28). With it, a range that does not state ``COLLATE "C"`` fails here."""
    cursor = EpochsDb().cursor()
    cursor.execute(
        f"INSERT INTO \"{TABLE}\" (scope, epoch, date_created, date_updated) VALUES ('*lane:ap|state:TX', 0, now(), now())"
    )
    bare = cursor.execute(f"SELECT scope FROM \"{TABLE}\" WHERE scope >= '*lane:ap|' AND scope < '*lane:ap}}'")
    assert bare.fetchall() == []
    coded = cursor.execute(
        f'SELECT scope FROM "{TABLE}" WHERE scope COLLATE "C" >= \'*lane:ap|\' AND scope COLLATE "C" < \'*lane:ap}}\''
    )
    assert coded.fetchall() == [("*lane:ap|state:TX",)]
