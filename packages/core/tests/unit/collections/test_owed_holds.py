"""the cleanup floor hold: an owed ``keys`` file of a bracket holds its table's quiet-time cleanup until its owner
confirms it (Pace 2026-12-03; ``threetears.core.collections.owed_holds``).

What these hold:

- a hold is one row by its key, written once however often it is written; a confirm removes it by its whole key, a
  table's drop removes all of its holds and no other table's;
- cleanup clears a held table to ``cleanup_floor(s_min)`` of its oldest hold, never past it, and to F once the hold is
  confirmed or released; a second table holding none is cleaned to F in the same pass; a stamped table likewise;
- the gauges say which table is held and how far below F;
- the hold check costs one keyed statement of at most two rows, at night size: 10,000 holds of the table and of
  others, and a large table.

The statements run on an in-process DuckDB (the keyed helpers' one spelling for PostgreSQL, YugabyteDB and DuckDB).
The read's plan on PostgreSQL and YugabyteDB: ``tests/integration/test_quiet_cleanup_plans_live.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import duckdb
import pytest
from prometheus_client import REGISTRY

from threetears.core.collections.cleanup_progress import CLEANUP_PROGRESS_TABLE
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.delta_recreate import DeltaRecreator, owed_file_confirmed
from threetears.core.collections.epoch_change import ChangedRow, advance_recording
from threetears.core.collections.owed_holds import (
    OWED_FILES_SCHEMA,
    OWED_FILES_TABLE,
    confirm_owed_file,
    hold_owed_file,
    OwedHold,
    oldest_owed_hold,
    release_owed_files,
)
from threetears.core.collections.quiet_cleanup import LoadGate, QuietCleanup
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.collections.scope_epochs import WHOLE, EpochSnapshot, ScopeEpochs
from threetears.core.ddl.row_epoch import ROW_STAMPED, cleanup_floor, row_versions
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE
from threetears.core.keyed import ThreadedDuckDB
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.testing.l1_tables import TEST_L1_TABLE
from threetears.epoch import EpochGenerationSource
from threetears.enforcement.no_whole_reads.schema import SchemaCatalog, collect_schema
from threetears.enforcement.no_whole_reads.sql import Reader, judge_sql


def _versioned(name: str) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key=("office_key", "candidate"),
        columns=[
            Column("office_key", STRING_TYPE),
            Column("candidate", STRING_TYPE),
            Column("join_state_code", STRING_TYPE),
            Column("votes", INT_TYPE, nullable=True),
        ],
        row_epoch=row_versions("join_state_code"),
        l1_eviction=TEST_L1_TABLE,
    )


_HELD = _versioned("oh_held")
_FREE = _versioned("oh_free")
_STAMPED = TableSchema(
    name="oh_runs",
    primary_key=("state", "run_id"),
    columns=[Column("state", STRING_TYPE), Column("run_id", STRING_TYPE), Column("rows", INT_TYPE)],
    row_epoch=ROW_STAMPED,
    l1_eviction=TEST_L1_TABLE,
)

_SCHEMA = "main"
_MODULE = "packages/core/src/threetears/core/collections/quiet_cleanup.py"

_DDL = f"""
CREATE TABLE oh_held (office_key TEXT, candidate TEXT, join_state_code TEXT, votes BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, candidate, epoch));
CREATE TABLE oh_free (office_key TEXT, candidate TEXT, join_state_code TEXT, votes BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, PRIMARY KEY (office_key, candidate, epoch));
CREATE TABLE oh_runs (state TEXT NOT NULL, run_id TEXT NOT NULL, rows BIGINT, epoch BIGINT NOT NULL,
    gone BOOLEAN NOT NULL DEFAULT false, epoch_bucket SMALLINT NOT NULL, PRIMARY KEY (state, run_id));
CREATE TABLE {RUN_MARKERS_TABLE} (table_name TEXT, scope TEXT, prefix TEXT, epoch BIGINT,
    PRIMARY KEY (table_name, scope, prefix, epoch));
CREATE TABLE {CLEANUP_PROGRESS_TABLE} (table_name TEXT, scope TEXT, cleaned_to BIGINT, PRIMARY KEY (table_name, scope));
CREATE TABLE {OWED_FILES_TABLE} (table_name TEXT, s_min BIGINT, file TEXT, s_max BIGINT,
    PRIMARY KEY (table_name, s_min, file));
"""

#: wall milliseconds the versions are stamped at: an hour apart, so a hold's floor (its s_min less 20 minutes) falls
#: between them
_HOUR = 3_600_000
_W0 = 1_800_000_000_000
_W1 = _W0 + _HOUR
_W2 = _W0 + 2 * _HOUR
#: F: past every version
_F = (_W0 + 3 * _HOUR) << 15
#: a hold whose floor lies just above the W1 versions: cleanup may clear what W1 supersedes, never W1 itself
_HOLD_S_MIN = (_W1 + 20 * 60 * 1000 + 1) << 15


def _file(table: str, n: int) -> str:
    return f"{table}/owed-{n:032x}.arrow"


def _followed_held() -> FollowedTable:
    """``oh_held`` as its owner's recreator follows it: an owed file of it is written under the delta files' root."""
    return FollowedTable(
        name="oh_held",
        key=("office_key", "candidate"),
        columns=tuple(Column(name, STRING_TYPE) for name in ("office_key", "candidate", "join_state_code")),
        delta_files=True,
    )


class _Epochs:
    """the scope epochs cleanup listens to, nothing loading."""

    def __init__(self) -> None:
        self.snap = EpochSnapshot(version=1, writing=None, epochs={WHOLE: 1, "state:NC": 1}, previous={})

    def on_change(self, listener: Callable[[], None]) -> Callable[[], None]:
        return lambda: None

    async def snapshot(self) -> EpochSnapshot:
        return self.snap


class _Spy(ThreadedDuckDB):
    """the DuckDB cleanup runs on, keeping every statement and the rows each read answered."""

    def __init__(self, conn: Any) -> None:
        super().__init__(conn)
        self.answers: list[tuple[str, int]] = []
        self.statements: list[str] = []

    async def answers_from_yugabyte(self) -> bool:
        return False

    async def fetch(self, query: str, /, *params: Any) -> list[dict[str, Any]]:
        answered = await super().fetch(query, *params)
        self.statements.append(query)
        self.answers.append((query, len(answered)))
        return answered

    async def fetch_arrow(self, query: str, /, *params: Any, types: Any, size: int | None = None) -> Any:
        answered = await super().fetch_arrow(query, *params, types=types, size=size)
        self.statements.append(query)
        return answered

    async def execute(self, query: str, /, *params: Any) -> str:
        answered = await super().execute(query, *params)
        self.statements.append(query)
        return answered


@pytest.fixture
def conn() -> duckdb.DuckDBPyConnection:
    held = duckdb.connect()
    for statement in _DDL.split(";"):
        if statement.strip():
            held.execute(statement)
    return held


def _cleanup(
    spy: _Spy,
    tables: tuple[TableSchema, ...] = (_HELD, _FREE),
    *,
    reminder: Callable[[OwedHold], None] | None = None,
    owed_files: str | None = OWED_FILES_TABLE,
) -> QuietCleanup:
    async def window() -> int | None:
        return _F

    return QuietCleanup(
        spy,
        tables,
        LoadGate(cast(ScopeEpochs, _Epochs())),
        window,
        scope_prefix="state:",
        owed_files=owed_files,
        owed_reminder=reminder,
    )


def _versions(conn: duckdb.DuckDBPyConnection, table: str) -> list[int]:
    """the epochs a table holds of its one key, oldest first."""
    return [row[0] for row in conn.execute(f"SELECT epoch FROM {table} ORDER BY epoch").fetchall()]


def _seed(conn: duckdb.DuckDBPyConnection, *tables: str) -> None:
    """one key in NC, three versions an hour apart."""
    for table in tables:
        for wall in (_W0, _W1, _W2):
            conn.execute(f"INSERT INTO {table} VALUES ('o1', 'a', 'NC', 1, ?, false)", [wall << 15])


def _gauge(name: str, table: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"table": table})


# -- the table: one row a hold, written once, removed by its key ------------------------------------------------------


def test_the_holds_table_is_keyed_by_table_then_s_min_then_file() -> None:
    """Flips if the key stops leading with the table and the bracket's floor: the oldest hold is then no longer the
    first row of the table's key range, and the hold check is no longer one seek."""
    assert OWED_FILES_SCHEMA.name == OWED_FILES_TABLE == "threetears_owed_files"
    assert OWED_FILES_SCHEMA.primary_key == ("table_name", "s_min", "file")


def test_cleanup_reads_only_its_own_schema_s_holds_table_or_none(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if cleanup takes a holds table under another name: its hold read names the owner's own holds table
    itself (``oldest_owed_hold``), so another name would be taken and never read, and its tables held by nothing."""
    with pytest.raises(ValueError, match="owed-file holds of the tables' own schema"):
        _cleanup(_Spy(conn), owed_files=f"elsewhere.{OWED_FILES_TABLE}")


async def test_a_hold_is_written_once_however_often_it_is_written(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if writing one file's hold twice (a retried caller) makes two rows or fails, or an empty bracket is
    held."""
    pool = ThreadedDuckDB(conn)
    for _ in range(2):
        await hold_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN, s_max=_F)
    assert conn.execute(f"SELECT table_name, s_min, file, s_max FROM {OWED_FILES_TABLE}").fetchall() == [
        ("oh_held", _HOLD_S_MIN, _file("oh_held", 1), _F)
    ]
    with pytest.raises(ValueError, match="never empty"):
        await hold_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 2), s_min=_F, s_max=_HOLD_S_MIN)


async def test_a_confirm_removes_its_hold_alone_and_a_second_confirm_removes_nothing(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a confirm removes another file's hold, leaves its own, or fails when repeated."""
    pool = ThreadedDuckDB(conn)
    await hold_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN, s_max=_F)
    await hold_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 2), s_min=_HOLD_S_MIN + 1, s_max=_F)
    assert await confirm_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN)
    assert not await confirm_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN)
    assert await oldest_owed_hold(pool, "oh_held") == OwedHold("oh_held", _HOLD_S_MIN + 1, _file("oh_held", 2))


async def test_a_tables_drop_releases_every_hold_of_it_and_no_other_tables(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a dropped table's holds stay (a hold whose owner is gone would hold nothing for ever, and a table of
    the same name made later would inherit it), or another table's go with them."""
    pool = ThreadedDuckDB(conn)
    for n in range(3):
        await hold_owed_file(pool, _SCHEMA, "oh_held", file=_file("oh_held", n), s_min=_HOLD_S_MIN + n, s_max=_F)
    await hold_owed_file(pool, _SCHEMA, "oh_free", file=_file("oh_free", 9), s_min=_HOLD_S_MIN, s_max=_F)
    assert await release_owed_files(pool, _SCHEMA, "oh_held") == 3
    assert await oldest_owed_hold(pool, "oh_held") is None
    assert await oldest_owed_hold(pool, "oh_free") == OwedHold("oh_free", _HOLD_S_MIN, _file("oh_free", 9))


def _holds(table: str, event: str) -> float:
    """``threetears_owed_file_holds_total`` for ``table`` and ``event`` in this process so far."""
    return REGISTRY.get_sample_value("threetears_owed_file_holds_total", {"table": table, "event": event}) or 0.0


async def test_each_hold_placed_confirmed_and_released_is_counted_once_by_its_event(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a hold's placing, its confirm (or a confirm finding it gone already) or its release with its table is
    not counted once in ``threetears_owed_file_holds_total``: the metric an operator sees holds come and go by."""
    pool = ThreadedDuckDB(conn)
    events = ("placed", "confirmed", "confirmed_absent", "released")
    before = {event: _holds("oh_counted", event) for event in events}
    await hold_owed_file(pool, _SCHEMA, "oh_counted", file=_file("oh_counted", 1), s_min=_HOLD_S_MIN, s_max=_F)
    await hold_owed_file(pool, _SCHEMA, "oh_counted", file=_file("oh_counted", 2), s_min=_HOLD_S_MIN + 1, s_max=_F)
    assert await confirm_owed_file(pool, _SCHEMA, "oh_counted", file=_file("oh_counted", 1), s_min=_HOLD_S_MIN)
    assert not await confirm_owed_file(pool, _SCHEMA, "oh_counted", file=_file("oh_counted", 1), s_min=_HOLD_S_MIN)
    assert await release_owed_files(pool, _SCHEMA, "oh_counted") == 1
    counted = {event: _holds("oh_counted", event) - before[event] for event in events}
    assert counted == {"placed": 2, "confirmed": 1, "confirmed_absent": 1, "released": 1}


# -- cleanup stops at the oldest hold, per table ----------------------------------------------------------------------


async def test_cleanup_stops_at_the_oldest_hold_and_goes_on_once_it_is_confirmed(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if cleanup removes a version at or above a held table's hold floor (the owner reads that bracket through
    the restore index), holds a table with no hold, or stays held once the hold is confirmed."""
    _seed(conn, "oh_held", "oh_free")
    spy = _Spy(conn)
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN, s_max=_F)
    # a newer hold: never the one that sets the floor
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 2), s_min=_HOLD_S_MIN + (_HOUR << 15), s_max=_F)

    held = await _cleanup(spy).clean()
    assert held.finished and held.floor == _F
    hold_floor = cleanup_floor(_HOLD_S_MIN)
    assert (_W1 << 15) < hold_floor < (_W2 << 15)
    # held: what W1 supersedes goes, W1 and W2 stay (at or above the hold's floor nothing goes)
    assert _versions(conn, "oh_held") == [_W1 << 15, _W2 << 15]
    # the table with no hold is cleared to F in the same pass: its newest version alone
    assert _versions(conn, "oh_free") == [_W2 << 15]
    assert _gauge("threetears_quiet_cleanup_owed_hold", "oh_held") == 1
    assert _gauge("threetears_quiet_cleanup_owed_hold_lag_ms", "oh_held") == (_W0 + 3 * _HOUR) - (_W1 + 1)
    assert _gauge("threetears_quiet_cleanup_owed_hold", "oh_free") == 0

    # the older file confirmed: the newer hold's floor lies above W2, so W1 goes
    assert await confirm_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN)
    await _cleanup(spy).clean()
    assert _versions(conn, "oh_held") == [_W2 << 15]

    # every hold confirmed: cleared to F, and the gauge falls
    assert await confirm_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 2), s_min=_HOLD_S_MIN + (_HOUR << 15))
    done = await _cleanup(spy).clean()
    assert done.finished
    assert _gauge("threetears_quiet_cleanup_owed_hold", "oh_held") == 0
    assert _gauge("threetears_quiet_cleanup_owed_hold_lag_ms", "oh_held") == 0


async def test_a_dropped_tables_release_lets_cleanup_reach_f(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a hold whose owner is gone keeps holding once its table is released (no time limit frees it; the
    release does)."""
    _seed(conn, "oh_held")
    spy = _Spy(conn)
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN, s_max=_F)
    await _cleanup(spy, (_HELD,)).clean()
    assert _versions(conn, "oh_held") == [_W1 << 15, _W2 << 15]
    assert await release_owed_files(spy, _SCHEMA, "oh_held") == 1
    await _cleanup(spy, (_HELD,)).clean()
    assert _versions(conn, "oh_held") == [_W2 << 15]


async def test_a_stamped_tables_gone_rows_are_held_too(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a stamped table's gone rows at or above its hold floor go (the hub's cleanup of stamped tables), or
    those below it stay."""
    for run, wall in (("r0", _W0), ("r2", _W2)):
        conn.execute("INSERT INTO oh_runs VALUES ('CA', ?, 1, ?, true, 3)", [run, wall << 15])
    spy = _Spy(conn)
    await hold_owed_file(spy, _SCHEMA, "oh_runs", file=_file("oh_runs", 1), s_min=_HOLD_S_MIN, s_max=_F)
    await _cleanup(spy, (_STAMPED,)).clean()
    assert [row[0] for row in conn.execute("SELECT run_id FROM oh_runs ORDER BY run_id").fetchall()] == ["r2"]
    rows = conn.execute(f"SELECT cleaned_to FROM {CLEANUP_PROGRESS_TABLE} WHERE table_name = 'oh_runs'").fetchall()
    assert rows and set(rows) == {(cleanup_floor(_HOLD_S_MIN),)}, "its progress is the hold's floor, never F"
    await confirm_owed_file(spy, _SCHEMA, "oh_runs", file=_file("oh_runs", 1), s_min=_HOLD_S_MIN)
    await _cleanup(spy, (_STAMPED,)).clean()
    assert conn.execute("SELECT run_id FROM oh_runs").fetchall() == []


async def test_a_round_whose_floor_has_not_moved_reads_no_hold(conn: duckdb.DuckDBPyConnection) -> None:
    """Flips if a table already cleared to F has its holds read again (nothing a hold keeps is left to clear)."""
    _seed(conn, "oh_free")
    spy = _Spy(conn)
    await _cleanup(spy, (_FREE,)).clean()
    spy.statements.clear()
    await _cleanup(spy, (_FREE,)).clean()
    assert not [query for query in spy.statements if OWED_FILES_TABLE in query]


# -- night size: the hold check is one keyed statement of at most two rows ---------------------------------------------


@pytest.fixture
def catalog(tmp_path: Path) -> SchemaCatalog:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "v001.sql").write_text(_DDL, encoding="utf-8")
    return collect_schema(tmp_path, (tmp_path / "src",))


async def test_the_hold_check_is_one_keyed_read_of_at_most_two_rows_at_night_size(
    conn: duckdb.DuckDBPyConnection, catalog: SchemaCatalog
) -> None:
    """Flips if the hold check reads more than one statement a table, more than two rows, or anything but the holds
    table's key prefix, however many holds the table and the schema keep (10,000 of the held table, 10,000 of
    another) and however large the table is (20,000 versions)."""
    conn.execute(
        "INSERT INTO oh_held SELECT 'o' || i::text, 'a', 'NC', 1, ?, false FROM range(10000) AS r(i)", [_W0 << 15]
    )
    conn.execute(
        "INSERT INTO oh_held SELECT 'o' || i::text, 'a', 'NC', 1, ?, false FROM range(10000) AS r(i)", [_W1 << 15]
    )
    conn.execute(
        f"INSERT INTO {OWED_FILES_TABLE} SELECT t, ? + i, t || '/owed-' || lpad(i::text, 32, '0') || '.arrow', ? "
        "FROM range(10000) AS r(i), (VALUES ('oh_held'), ('oh_other')) AS n(t)",
        [_HOLD_S_MIN, _F],
    )
    spy = _Spy(conn)
    await _cleanup(spy, (_HELD,)).clean()
    checks = [(query, rows) for query, rows in spy.answers if OWED_FILES_TABLE in query]
    assert len(checks) == 1, checks
    [(query, rows)] = checks
    assert rows <= 2
    reader = Reader(catalog, frozenset({f"{_MODULE}::QuietCleanup._held_floor"}))
    assert not judge_sql(query, reader), "the hold check reads by the holds table's key prefix"
    assert 't."table_name" = $1' in query and "LIMIT" in query.upper()
    # every W0 version went (W1 supersedes it, below the hold's floor); every W1 version stayed
    assert conn.execute("SELECT count(*) FROM oh_held").fetchone() == (10_000,)


async def test_the_oldest_hold_is_read_whole_by_the_one_statement_that_reads_its_s_min(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if the oldest hold's file costs a statement more, or a row more, than its ``s_min`` alone did: one keyed
    statement of the table's key prefix, its two key columns, a page of one and its look past it."""
    spy = _Spy(conn)
    for n in range(5):
        await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", n), s_min=_HOLD_S_MIN + 5 - n, s_max=_F)
    spy.answers.clear()
    assert await oldest_owed_hold(spy, "oh_held") == OwedHold("oh_held", _HOLD_S_MIN + 1, _file("oh_held", 4))
    [(query, rows)] = spy.answers
    assert rows <= 2 and 't."table_name" = $1' in query and "LIMIT" in query.upper()
    assert '"s_min"' in query and '"file"' in query and '"s_max"' not in query


# -- the owner reminded: the hold row is the reminder of a file written and never reported ----------------------------


async def test_cleanup_reminds_the_owner_of_each_held_table_s_oldest_hold_once_a_pass(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Flips if a pass that finds a table held does not hand its owner the oldest hold (its file would hold cleanup
    until the table is dropped once its report was lost), hands it more than once a pass or a newer hold, reminds of a
    table holding none, reads a statement more for it, or reminds anyone when the schema has no holds table."""
    _seed(conn, "oh_held", "oh_free")
    conn.execute("INSERT INTO oh_runs VALUES ('CA', 'r0', 1, ?, true, 3)", [_W0 << 15])
    spy = _Spy(conn)
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 1), s_min=_HOLD_S_MIN, s_max=_F)
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=_file("oh_held", 2), s_min=_HOLD_S_MIN + 1, s_max=_F)
    await hold_owed_file(spy, _SCHEMA, "oh_runs", file=_file("oh_runs", 3), s_min=_HOLD_S_MIN, s_max=_F)
    reminded: list[OwedHold] = []
    spy.statements.clear()

    await _cleanup(spy, (_HELD, _FREE, _STAMPED), reminder=reminded.append).clean()

    assert reminded == [
        OwedHold("oh_held", _HOLD_S_MIN, _file("oh_held", 1)),
        OwedHold("oh_runs", _HOLD_S_MIN, _file("oh_runs", 3)),
    ]
    # one hold read a table behind F, the reminder's included: nothing more read for it
    assert len([query for query in spy.statements if OWED_FILES_TABLE in query]) == 3

    # the next pass: still held (the table is behind F), so reminded again, once
    reminded.clear()
    await _cleanup(spy, (_HELD,), reminder=reminded.append).clean()
    assert reminded == [OwedHold("oh_held", _HOLD_S_MIN, _file("oh_held", 1))]

    # no holds table: nothing read, nobody reminded
    reminded.clear()
    spy.statements.clear()
    await _cleanup(spy, (_HELD,), reminder=reminded.append, owed_files=None).clean()
    assert reminded == [] and not [query for query in spy.statements if OWED_FILES_TABLE in query]


async def test_an_owner_that_restarted_after_writing_a_held_file_is_reminded_of_it_and_finds_it_confirmed(
    conn: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    """The restart case end to end. Flips if an owner that wrote a held file and stopped before reporting it (its
    report lost) is never offered the file again by objects built anew over the same volume and holds table: the
    new recreator answers it ``present`` and tells no one (it wrote nothing), so only cleanup's read of the hold can
    name it, and the owner's check must find it confirmed so it can report it."""
    _seed(conn, "oh_held")
    spy = _Spy(conn)
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    owed = _file("oh_held", 7)
    token = await advance_recording(
        source,
        "oh_held",
        [ChangedRow(ids=["o1", "a"])],
        owed_delta_file=owed,
        owed_kind="keys",
        s_min=_HOLD_S_MIN,
        s_max=_F,
    )
    await hold_owed_file(spy, _SCHEMA, "oh_held", file=owed, s_min=_HOLD_S_MIN, s_max=_F)
    record = await source.change("oh_held", str(token))
    assert record is not None

    # before the restart: the file is written, and the report the hook would schedule is lost with the process
    first_told: list[tuple[OwedHold, str]] = []
    first = DeltaRecreator(
        [_followed_held()],
        None,
        source,
        root=tmp_path,
        owed_written=lambda hold, epoch: first_told.append((hold, epoch)),
    )
    assert await first.confirm_owed("oh_held", record) == "recreated"
    assert first_told == [(OwedHold("oh_held", _HOLD_S_MIN, owed), str(token))]

    # after it: new objects over the same volume and holds table
    told_again: list[tuple[OwedHold, str]] = []
    again = DeltaRecreator(
        [_followed_held()],
        None,
        source,
        root=tmp_path,
        owed_written=lambda hold, epoch: told_again.append((hold, epoch)),
    )
    assert await again.confirm_owed("oh_held", record) == "present"
    assert told_again == [], "a file already written is not written again, so the write hook is silent"
    reminded: list[OwedHold] = []
    await _cleanup(spy, (_HELD,), reminder=reminded.append).clean()
    assert reminded == [OwedHold("oh_held", _HOLD_S_MIN, owed)]
    assert await owed_file_confirmed(tmp_path, "oh_held", reminded[0].file)

    # the owner reports it, the hub confirms it: the hold goes and the next pass reminds no one
    assert await confirm_owed_file(spy, _SCHEMA, "oh_held", file=owed, s_min=_HOLD_S_MIN)
    reminded.clear()
    await _cleanup(spy, (_HELD,), reminder=reminded.append).clean()
    assert reminded == []
