"""quiet-time cleanup of versioned tables (``design-append-only-l3.md`` decision 5, build plan chunk 6).

Cleanup removes a key's versions superseded below the restore window's floor, a "gone" marker below it with every older
version of its key, and a run marker below it after its run's rows; it never touches a version at or above the floor,
which a restore could read. It runs only while nothing loads, and stops before its next batch when a load starts. Every
statement it sends is keyed.

The statements run on an in-process DuckDB (the keyed helpers' one spelling for PostgreSQL, YugabyteDB and DuckDB), so
what is removed is the database's answer, not a double's. The live check (``tests/integration/
test_quiet_cleanup_plans_live.py``) proves the plans on YugabyteDB.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from threetears.core.backends.broker_generation import CLEANUP_DELETE_FIELD, CLEANUP_FLOOR_FIELD
from threetears.core.collections import quiet_cleanup
from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_TABLE
from threetears.core.collections.quiet_cleanup import held_window_floor, log_window_floor
from threetears.core.collections.schema_backed import TableSchema
from threetears.core.ddl.row_epoch import cleanup_floor, epoch_wall_ms, row_versions
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, table_reset_marker_sql
from threetears.core.keyed import delete_keyed, read_keyed_arrow
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.enforcement.no_whole_reads.schema import SchemaCatalog, collect_schema
from threetears.enforcement.no_whole_reads.sql import Reader, judge_sql
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource

from packages.core.tests.unit.collections.quiet_cleanup_world import (
    DDL,
    MODULE,
    PROJECTIONS_COLUMNS,
    PROJECTIONS_KEY,
    PROJECTIONS_TABLE,
    RESULTS_COLUMNS,
    RESULTS_KEY,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    World,
    at,
    open_world,
    result,
)

_RESULTS = TableSchema(
    name=RESULTS_TABLE,
    primary_key=RESULTS_KEY,
    columns=list(RESULTS_COLUMNS),
    row_epoch=row_versions(SCOPE_COLUMN),
    l1_eviction=TEST_L1_TABLE,
)

_PROJECTIONS = TableSchema(
    name=PROJECTIONS_TABLE,
    primary_key=PROJECTIONS_KEY,
    columns=list(PROJECTIONS_COLUMNS),
    row_epoch=row_versions(SCOPE_COLUMN),
    l1_eviction=TEST_L1_TABLE,
)


@pytest.fixture
def world() -> World:
    return open_world((_RESULTS, _PROJECTIONS))


def _projection(conn: Any, run: int, geo: str, epoch: int) -> None:
    conn.execute("INSERT INTO cl_projections VALUES ('NC', ?, ?, 1, ?, false)", [run, geo, epoch])


# -- in any order: no key comes back, and everything removable goes -----------------------------------------------


@pytest.mark.parametrize(
    "floors",
    [(5, 15, 25, 35, 45), (45,), (25, 45), (15, 45), (35, 45), (5, 45)],
    ids=["oldest-first", "all-at-once", "middle-first", "early", "late", "nothing-then-all"],
)
async def test_whatever_order_versions_go_in_no_key_comes_back_and_all_go(
    world: World, floors: tuple[int, ...]
) -> None:
    """a key whose newest version is a marker never shows an older live version, a key's newest live version never
    goes, and once the floor passes everything, each key holds its newest live version alone, or nothing."""
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(20))
    result(world.conn, ("o1", "a"), "NC", at(30), gone=True)
    result(world.conn, ("o2", "a"), "VA", at(10))
    result(world.conn, ("o2", "a"), "VA", at(20), gone=True)
    result(world.conn, ("o2", "a"), "VA", at(40))
    for floor in floors:
        await world.cleanup(at(floor), batch=1).clean()
        held = world.rows("cl_results")
        o1 = sorted(row for row in held if row[0] == "o1")
        # o1's newest is its marker: if any of it is left, the marker is too, so no older version reads as live
        assert not o1 or o1[-1] == ("o1", "a", at(30), True)
        # o2's newest live version never goes
        assert ("o2", "a", at(40), False) in held
    assert world.rows("cl_results") == {("o2", "a", at(40), False)}


async def test_a_keys_older_versions_go_with_or_before_its_gone_marker_across_statements(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a delete statement removes a key's gone marker while an older version of that key is still held: a
    by-key read of L3 between that statement and the next would answer the older version as live. The deletes go two
    stored keys a statement, the read answers every version newest first, and two keys' versions interleave so a
    statement's boundary falls inside a key."""

    async def newest_first(*args: Any, **kwargs: Any) -> list[Any]:
        # the few keys go in one read statement, so each table sorted is the whole answer newest first
        return [table.sort_by([("epoch", "descending")]) for table in await read_keyed_arrow(*args, **kwargs)]

    monkeypatch.setattr(quiet_cleanup, "read_keyed_arrow", newest_first)
    monkeypatch.setattr(quiet_cleanup, "delete_keyed", partial(delete_keyed, batch=2))
    markers = {("o1", "a"): at(40), ("o2", "a"): at(31)}
    for epoch in (10, 20, 30):
        result(world.conn, ("o1", "a"), "NC", at(epoch))
    result(world.conn, ("o1", "a"), "NC", at(40), gone=True)
    for epoch in (11, 21):
        result(world.conn, ("o2", "a"), "NC", at(epoch))
    result(world.conn, ("o2", "a"), "NC", at(31), gone=True)
    seen: list[set[tuple[Any, ...]]] = []

    def held_after_each_delete(query: str) -> None:
        if query.lstrip().upper().startswith("DELETE") and "cl_results" in query:
            seen.append(world.rows("cl_results"))

    world.spy.after = held_after_each_delete
    swept = await world.cleanup(at(100)).clean()
    assert swept.finished and swept.removed == 7
    assert world.rows("cl_results") == set()
    # two stored keys a statement: the seven rows went in four statements
    assert len(seen) == 4, seen
    for held in seen:
        for key, marker in markers.items():
            if (*key, marker, True) not in held:
                assert not [row for row in held if row[:2] == key and row[2] < marker], (key, held)


# -- the window: never a version a restore could read ----------------------------------------------------------------


@dataclass(frozen=True)
class _State:
    first_seq: int
    last_seq: int


@dataclass(frozen=True)
class _Record:
    s_min: int | None


class _Log:
    def __init__(self, state: _State | None, oldest: _Record | None) -> None:
        self._state, self._oldest = state, oldest
        self.asked: list[int] = []

    async def log_state(self) -> _State | None:
        return self._state

    async def oldest_held(self, seq: int) -> _Record | None:
        self.asked.append(seq)
        return self._oldest


async def test_the_floor_lies_below_every_restore_from_a_mark_the_log_still_holds() -> None:
    s_min = (1_700_000_000_000 << 15) | 7
    log = _Log(_State(first_seq=40, last_seq=90), _Record(s_min))
    floor = await log_window_floor(log)
    assert log.asked == [40]
    assert floor == cleanup_floor(s_min)
    # a restore from a mark taken at or after the oldest record's commit reads from (T - 10 min) << 15: the floor is
    # below it even for a writer clock S ahead of the mark's
    margin_ms = 10 * 60 * 1000
    earliest_mark_ms = epoch_wall_ms(s_min) - 5 * 1000
    assert floor is not None and floor <= (earliest_mark_ms - margin_ms) << 15


@pytest.mark.parametrize(
    "log",
    [
        _Log(None, None),
        _Log(_State(first_seq=1, last_seq=0), None),
        _Log(_State(first_seq=0, last_seq=0), None),
        _Log(_State(first_seq=3, last_seq=9), _Record(None)),
        _Log(_State(first_seq=3, last_seq=9), None),
    ],
    ids=["no-log", "empty-log", "never-written-log", "unstamped-oldest", "none-held"],
)
async def test_an_unknown_window_removes_nothing(log: _Log, world: World) -> None:
    result(world.conn, ("o1", "a"), "NC", at(1))
    result(world.conn, ("o1", "a"), "NC", at(2))
    before = world.rows("cl_results")
    assert await log_window_floor(log) is None
    swept = await world.cleanup(None).clean()
    assert (swept.removed, swept.floor) == (0, None)
    assert world.rows("cl_results") == before


async def test_an_oldest_record_aged_out_after_the_state_read_takes_the_next_held_ones_floor() -> None:
    """Flips if the floor reads only the sequence the state named as first: the log's front ages out at about 1.5
    records a second on cobalt dev, and 3 of 6 cleanup passes found it gone between the state read and the read by
    sequence. The owner's ruling 2026-12-15: the next record held answers, its F the same or higher."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    stamp = (1_700_000_000_000 << 15) | 3
    for at_seq in range(1, 6):
        await source.advance_with_change("quiet_rows", None, keys_unknown=True, s_min=stamp + at_seq)
    bus.change_log(EPOCH_CHANGES_BUCKET).age_out(2)
    state = await source.log_state()
    assert state is not None and state.first_seq == 3
    bus.change_log(EPOCH_CHANGES_BUCKET).age_out(3)  # record 3 leaves after the state was read

    assert await held_window_floor(source, state) == cleanup_floor(stamp + 4)


async def test_a_log_that_holds_no_record_from_the_states_first_on_has_no_floor() -> None:
    """Flips if a log whose every record aged out after its state was read gives a floor: nothing bounds it."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus)
    await source.start_log()
    for at_seq in range(1, 4):
        await source.advance_with_change(
            "quiet_rows", None, keys_unknown=True, s_min=(1_700_000_000_000 << 15) + at_seq
        )
    state = await source.log_state()
    assert state is not None and state.first_seq == 1
    bus.change_log(EPOCH_CHANGES_BUCKET).age_out(3)

    assert await held_window_floor(source, state) is None


async def test_a_never_written_log_asks_for_no_record() -> None:
    # a stream nothing was ever published to reports first_seq=0, last_seq=0; NATS answers a read of sequence 0 with
    # a 400, so the floor must not ask for it (a hub starting on a fresh change log failed to start on that read)
    log = _Log(_State(first_seq=0, last_seq=0), _Record(1))
    assert await log_window_floor(log) is None
    assert log.asked == []


async def test_cleanup_never_touches_a_version_at_or_above_the_floor(world: World) -> None:
    floor = at(100)
    # a key superseded below the floor, then again above it; a marker above it; a run marked gone above it
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(100))
    result(world.conn, ("o1", "a"), "NC", at(150))
    result(world.conn, ("o2", "a"), "VA", at(20))
    result(world.conn, ("o2", "a"), "VA", at(120), gone=True)
    _projection(world.conn, 7, "g1", at(30))
    world.conn.execute(f"INSERT INTO {RUN_MARKERS_TABLE} VALUES ('cl_projections', 'NC', '{'NC'}\x1f7', ?)", [at(130)])
    restorable = {row for row in world.rows("cl_results") if row[2] >= floor}
    swept = await world.cleanup(floor).clean()
    assert swept.finished
    held = world.rows("cl_results")
    assert restorable <= held
    # below the floor, only what a version at or above it supersedes would go, and that waits for the floor to pass it
    assert ("o1", "a", at(10), False) in held
    assert ("o2", "a", at(20), False) in held
    assert world.rows("cl_projections") == {(7, "g1", at(30), False)}
    assert world.markers() == {("NC\x1f7", at(130))}


async def test_a_superseded_version_below_the_floor_goes_and_the_newest_stays(world: World) -> None:
    for offset in (10, 20, 30):
        result(world.conn, ("o1", "a"), "NC", at(offset))
    swept = await world.cleanup(at(100)).clean()
    assert swept.removed == 2
    assert world.rows("cl_results") == {("o1", "a", at(30), False)}


async def test_a_key_is_removed_fully_after_its_marker_ages_out(world: World) -> None:
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(20))
    result(world.conn, ("o1", "a"), "NC", at(30), gone=True)
    result(world.conn, ("o9", "a"), "NC", at(10))
    # the marker still inside the window: only the version its newer one supersedes goes
    await world.cleanup(at(25)).clean()
    assert world.rows("cl_results") == {
        ("o1", "a", at(20), False),
        ("o1", "a", at(30), True),
        ("o9", "a", at(10), False),
    }
    # the marker aged out: the key goes whole, marker and every version
    await world.cleanup(at(31)).clean()
    assert world.rows("cl_results") == {("o9", "a", at(10), False)}


async def test_a_gone_run_goes_row_by_row_and_then_its_marker(world: World) -> None:
    for geo in ("g1", "g2", "g3"):
        _projection(world.conn, 7, geo, at(10))
    # the run written again after it was marked gone: that version is live
    _projection(world.conn, 7, "g1", at(60))
    world.conn.execute(f"INSERT INTO {RUN_MARKERS_TABLE} VALUES ('cl_projections', 'NC', 'NC\x1f7', ?)", [at(50)])
    swept = await world.cleanup(at(100), batch=2).clean()
    assert swept.finished
    assert world.rows("cl_projections") == {(7, "g1", at(60), False)}
    assert world.markers() == set()


async def test_a_reset_marker_below_the_floor_is_removed_and_one_above_it_kept(world: World) -> None:
    """Flips if a table's older reset marker (scope chr(30), empty prefix) below F is never removed (cleanup read real
    scope values alone), its newest below F is removed (an aged-out reader asks it), one at or above F (a restore may
    still read it) is removed, a run marker is taken for one, or a round whose floor has not moved reads the markers
    again."""
    reset = f"INSERT INTO {RUN_MARKERS_TABLE} VALUES (?, chr(30), '', ?)"
    world.conn.execute(reset, ["cl_results", at(5)])
    world.conn.execute(reset, ["cl_results", at(10)])
    world.conn.execute(reset, ["cl_results", at(150)])
    world.conn.execute(reset, ["cl_projections", at(15)])
    world.conn.execute(reset, ["cl_projections", at(20)])
    # a run marker above the floor: not a reset's, and not yet past F
    world.conn.execute(f"INSERT INTO {RUN_MARKERS_TABLE} VALUES ('cl_projections', 'NC', 'NC\x1f7', ?)", [at(130)])
    swept = await world.cleanup(at(100)).clean()
    assert swept.finished and swept.removed == 2
    held = {
        tuple(row) for row in world.conn.execute(f"SELECT table_name, scope, epoch FROM {RUN_MARKERS_TABLE}").fetchall()
    }
    assert held == {
        ("cl_results", "\x1e", at(10)),
        ("cl_results", "\x1e", at(150)),
        ("cl_projections", "\x1e", at(20)),
        ("cl_projections", "NC", at(130)),
    }
    world.spy.statements.clear()
    again = await world.cleanup(at(100)).clean()
    assert again.finished and again.removed == 0
    assert all(CLEANUP_PROGRESS_TABLE in query for query in world.spy.statements), world.spy.statements


def _reset(conn: Any, table: str, epoch: int) -> None:
    """a table's reset marker, as the writer's statement writes it."""
    conn.execute(table_reset_marker_sql(), [table, epoch])


async def test_every_version_below_a_reset_marker_under_the_floor_goes_and_then_the_marker(world: World) -> None:
    """Flips if a version a reset marker under F hides is kept (one visited in an earlier round, below its scope's
    progress, most of all), a version written after the marker goes, or the marker goes before the versions it hides;
    or if a reset marker still inside the restore window (at or above F) has its versions or itself removed."""
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o2", "b"), "VA", at(20))
    result(world.conn, ("o3", "c"), "VA", at(22))
    result(world.conn, ("o3", "c"), "VA", at(24), gone=True)
    # an earlier round cleared both scopes to 25: the versions at 10 and 20 were each their key's newest then
    assert (await world.cleanup(at(25)).clean()).finished
    assert world.rows("cl_results") == {("o1", "a", at(10), False), ("o2", "b", at(20), False)}
    # the reset at 30, then its transaction's own row of o1 at 40; another table reset inside the window, at 150
    _reset(world.conn, "cl_results", at(30))
    result(world.conn, ("o1", "a"), "NC", at(40))
    _projection(world.conn, 7, "g1", at(10))
    _reset(world.conn, "cl_projections", at(150))
    swept = await world.cleanup(at(100)).clean()
    assert swept.finished
    assert world.rows("cl_results") == {("o1", "a", at(40), False)}
    assert world.rows("cl_projections") == {(7, "g1", at(10), False)}
    # cl_results's newest marker stays below F (an aged-out reader asks it), every version it hides gone
    assert world.markers() == {("", at(30)), ("", at(150))}


async def test_a_reset_marker_stays_until_every_version_it_hides_is_gone(world: World) -> None:
    """Flips if a load starting mid-way through the versions a reset hides leaves the marker removed while some of
    them remain (they would come back), or the next round does not finish them."""
    for index in range(4):
        result(world.conn, (f"o{index}", "a"), "NC", at(10 + index))
    _reset(world.conn, "cl_results", at(30))
    cleanup = world.cleanup(at(100), batch=2)

    def begin_after_first_delete(query: str) -> None:
        if query.lstrip().upper().startswith("DELETE"):
            world.spy.after = None
            world.epochs.change(writing=2)

    world.spy.after = begin_after_first_delete
    swept = await cleanup.clean()
    assert swept.paused
    assert len(world.rows("cl_results")) == 2
    assert world.markers() == {("", at(30))}
    world.epochs.change(writing=None)
    assert (await cleanup.clean()).finished
    assert world.rows("cl_results") == set()
    # the table's newest marker stays (an aged-out reader asks it); every version it hides is gone
    assert world.markers() == {("", at(30))}


async def test_cleanup_keeps_a_tables_newest_reset_marker_reads_it_once_and_drops_it_for_a_newer(
    world: World,
) -> None:
    """Flips if quiet cleanup deletes a table's NEWEST reset marker below F (prod 2026-12-02: a reader whose change log
    aged out asks the markers whether the table was emptied, and a deleted one answers "never" -- a real emptying
    missed), keeps an older one, reads the kept marker again on a later round, or keeps it once a newer one is below
    F too."""
    _reset(world.conn, "cl_results", at(10))
    _reset(world.conn, "cl_results", at(20))
    swept = await world.cleanup(at(100)).clean()
    assert swept.finished and swept.removed == 1
    assert world.markers() == {("", at(20))}
    # a later round, its floor moved: each table's one keyed read of its reset markers, [100, 110), finds none (the
    # kept one is below the progress) and no statement deletes one
    world.spy.statements.clear()
    world.spy.answers.clear()
    world.epochs.change(version=2)
    assert (await world.cleanup(at(110)).clean()).finished
    read = [(query, rows) for query, rows in world.spy.answers if RUN_MARKERS_TABLE in query]
    assert read and not any(rows for _, rows in read), read
    deletes = [query for query in world.spy.statements if query.lstrip().upper().startswith("DELETE")]
    assert not any(RUN_MARKERS_TABLE in query for query in deletes), deletes
    assert world.markers() == {("", at(20))}
    # a newer reset, then F past it: the kept one goes, unread, and the newer stays
    _reset(world.conn, "cl_results", at(130))
    world.epochs.change(version=3)
    swept = await world.cleanup(at(200)).clean()
    assert swept.finished and swept.removed == 1
    assert world.markers() == {("", at(130))}


# -- only while nothing loads -----------------------------------------------------------------------------------------


async def test_cleanup_does_nothing_while_a_load_is_on(world: World) -> None:
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(20))
    world.epochs.change(writing=2)
    swept = await world.cleanup(at(100)).clean()
    assert swept.paused and swept.removed == 0
    assert world.spy.statements == []
    # a scope pending (touched, not committed) is a load too; one a commit withheld is not
    world.epochs.change(writing=None, pending=frozenset({"state:NC"}))
    assert (await world.cleanup(at(100)).clean()).paused
    world.epochs.change(pending=frozenset({"state:NC"}), withheld=frozenset({"state:NC"}))
    assert (await world.cleanup(at(100)).clean()).finished


async def test_cleanup_pauses_within_one_batch_when_a_load_starts_and_resumes_where_it_stopped(world: World) -> None:
    for index in range(6):
        key = (f"o{index}", "a")
        result(world.conn, key, "NC", at(10 + index))
        result(world.conn, key, "NC", at(50 + index))
    cleanup = world.cleanup(at(100), batch=2)

    def begin_after_first_delete(query: str) -> None:
        if query.lstrip().upper().startswith("DELETE"):
            world.spy.after = None
            world.epochs.change(writing=2)

    world.spy.after = begin_after_first_delete
    swept = await cleanup.clean()
    assert swept.paused and not swept.finished
    # the batch in flight finished (its delete was its last statement), and nothing was sent after it
    assert world.spy.statements[-1].lstrip().upper().startswith("DELETE")
    # the first delete is the batch visiting o0 and o1's newer versions: their older two go
    assert swept.removed == 2
    sent = len(world.spy.statements)
    # still loading: a look, and no statement
    assert (await cleanup.clean()).paused
    assert len(world.spy.statements) == sent
    # the load committed: cleanup resumes past the last version it visited, and finishes
    world.epochs.change(writing=None)
    resumed = await cleanup.clean()
    assert resumed.finished
    assert world.rows("cl_results") == {(f"o{index}", "a", at(50 + index), False) for index in range(6)}
    assert swept.removed + resumed.removed == 6


async def test_a_round_whose_floor_has_not_moved_reads_no_data(world: World) -> None:
    result(world.conn, ("o1", "a"), "NC", at(10))
    result(world.conn, ("o1", "a"), "NC", at(20))
    await world.cleanup(at(100)).clean()
    world.spy.statements.clear()
    world.epochs.change(version=2)
    again = await world.cleanup(at(100)).clean()
    assert again.finished and again.removed == 0
    assert all(CLEANUP_PROGRESS_TABLE in query for query in world.spy.statements), world.spy.statements


async def test_a_load_starting_is_heard_with_no_read(world: World) -> None:
    await world.gate.look()
    looks = world.epochs.looks
    assert not world.gate.stirred
    world.epochs.change(writing=3)
    assert world.gate.stirred
    assert world.epochs.looks == looks


# -- keyed statements only --------------------------------------------------------------------------------------------


@pytest.fixture
def catalog(tmp_path: Path) -> SchemaCatalog:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "v001.sql").write_text(DDL, encoding="utf-8")
    return collect_schema(tmp_path, (tmp_path / "src",))


async def test_every_statement_cleanup_sends_is_keyed(world: World, catalog: SchemaCatalog) -> None:
    for index in range(5):
        result(world.conn, (f"o{index}", "a"), "NC", at(10 + index))
        result(world.conn, (f"o{index}", "a"), "NC", at(30 + index), gone=index % 2 == 0)
    for geo in ("g1", "g2", "g3"):
        _projection(world.conn, 7, geo, at(10))
    world.conn.execute(f"INSERT INTO {RUN_MARKERS_TABLE} VALUES ('cl_projections', 'NC', 'NC\x1f7', ?)", [at(50)])
    swept = await world.cleanup(at(100), batch=2).clean()
    assert swept.finished and swept.removed
    names = frozenset(
        f"{MODULE}::QuietCleanup.{name}" for name in ("_candidates", "_clear", "_clear_runs", "_cleaned_to", "_record")
    )
    reader = Reader(catalog, names)
    found = {query: judge_sql(query, reader) for query in world.spy.statements}
    # the judge is no rubber stamp: a delete by the epoch alone, or a filter off the key, is a whole read
    assert judge_sql("DELETE FROM cl_results WHERE epoch < $1", reader)
    assert judge_sql("SELECT * FROM cl_results WHERE votes = $1", reader)
    assert not {query: hits for query, hits in found.items() if hits}
    assert not any("TRUNCATE" in query.upper() for query in world.spy.statements)
    # the scope's versions are read through its (scope, epoch, key) range, a page at a time
    assert any('t."join_state_code" = ' in query and "LIMIT" in query.upper() for query in world.spy.statements)


# -- the broker can tell cleanup's deletes, and bound them ------------------------------------------------------------


async def test_every_delete_of_a_versioned_table_says_it_is_cleanups_with_its_floor(world: World) -> None:
    """Flips if a delete of a versioned table goes out unmarked (the broker refuses every other delete of one), names
    a floor other than the one it was worked out against, or a point delete carries no epoch bound of its own; and if
    any other statement claims to be cleanup's."""
    floor = at(100)
    for index in range(3):
        result(world.conn, (f"o{index}", "a"), "NC", at(10 + index))
        result(world.conn, (f"o{index}", "a"), "NC", at(30 + index))
    for geo in ("g1", "g2"):
        _projection(world.conn, 7, geo, at(10))
    world.conn.execute(f"INSERT INTO {RUN_MARKERS_TABLE} VALUES ('cl_projections', 'NC', 'NC\x1f7', ?)", [at(50)])
    swept = await world.cleanup(floor, batch=2).clean()
    assert swept.finished and swept.removed
    sent = list(zip(world.spy.statements, world.spy.fields, strict=True))
    versioned = [
        (query, fields)
        for query, fields in sent
        if "DELETE FROM" in query.upper()
        and any(f'"{table}"' in query.upper().split("WHERE")[0].lower() for table in ("cl_results", "cl_projections"))
    ]
    point = [query for query, _ in versioned if "LIMIT" not in query.upper()]
    runs = [query for query, _ in versioned if "LIMIT" in query.upper()]
    # superseded versions by their whole stored key, and a run's rows by its prefix
    assert point and runs, sent
    for query, fields in versioned:
        assert fields.get(CLEANUP_DELETE_FIELD) is True and fields.get(CLEANUP_FLOOR_FIELD) == floor, query
    for query in point:
        # the point delete bounds itself below F in its own WHERE, past the keys it names: no key can reach F
        assert re.search(r'\) AND \(?"epoch" < \$\d+\)?$', query.rstrip()), query
    others = [fields for query, fields in sent if (query, fields) not in versioned]
    assert others and not any(CLEANUP_DELETE_FIELD in fields for fields in others)
