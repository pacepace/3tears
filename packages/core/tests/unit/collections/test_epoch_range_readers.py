"""The ring's readers read the tables' own versions in an epoch range: the restore's read, narrowed (chunk 7).

Append-only L3 (``design-append-only-l3.md`` decision 3). Each reader that read the change-note ring until 0.95 reads
what a table changed in a bracket from the table itself: a versioned table's changed scopes (its scope epochs'
``last_epoch``), each one range of its ``(scope, epoch, key...)`` index between the bracket's floor and ceiling; a
stamped table's 16 ``(epoch_bucket, epoch)`` ranges. What each one does with it is what it did with the notes:

- the writers' backstop (``lost_writes.announce_window``) names a dead writer's rows, gone markers among them, and
  re-records a run deleted in the window whole by its prefix; more rows than one record names are recorded keys
  unknown with the window as their bracket;
- the keys-unknown pages (``noted_keys_page``, the hub's ``l3.noted_keys`` door, ``PoolNotedKeysReader``) page every
  key of a bracket, a tenant's own, across pages bounded by rows and by bytes, ``whole_table`` for a run deleted in it;
- the delta writer's lost-file recovery (``DeltaFolds``' noted keys, through ``noted_key_pages``) writes every key of the
  lost record's bracket.

Each read is keyed: the statement spy holds every data read of a versioned table to its scope and the bracket's
bounds, and the no-whole-reads rule judges it keyed. The database is ``epoch_range_db``: DuckDB for the data, the
catalog from the declarations.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.collections.epoch_range_db import (
    EPOCHS,
    RESULTS,
    SCHEMA,
    SCOPE,
    STAMPED,
    VERSIONED,
    RangeDb,
)
from threetears.core.collections.change_notes import PoolNotedKeysReader, noted_keys_page
from threetears.core.collections.copy_follower import FollowedTable
from threetears.core.collections.delta_files import read_delta_key_rows
from threetears.core.collections.delta_recreate import DeltaRecreator
from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.collections.lost_writes import announce_window
from threetears.core.collections.noted_keys import NotedKeysPage, noted_key_pages
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column
from threetears.core.ddl.row_epoch import RESTORE_BUCKETS
from threetears.core.tenancy import schema_tenant
from threetears.enforcement.no_whole_reads.schema import collect_schema
from threetears.enforcement.no_whole_reads.sql import Reader, judge_sql

#: the bracket every test reads: a lost write's window, on the database's clock
_SINCE = datetime(2026, 11, 3, 20, 0, tzinfo=UTC)
_UNTIL = _SINCE + timedelta(seconds=40)
#: the bracket's epochs: the first stamp of its start's millisecond to the last of its end's (``wall_ms << 15``)
_FLOOR = int(_SINCE.timestamp() * 1000) << 15
_CEILING = ((int(_UNTIL.timestamp() * 1000) + 1) << 15) - 1

#: the platform schema's tenant: every row of the two tables, which are schema-tenancy tables in it
_TENANT = schema_tenant(SCHEMA)

#: the most rows one announced table's epoch names (``lost_writes``' record bound): one more is recorded keys unknown
_MAX_NOTED_ROWS = 10_000

#: the read the (scope, epoch) index names as its purpose (the restore's, which these readers share)
_READ = "packages/core/src/threetears/core/collections/epoch_reads.py::_range_page"


class _Source:
    """a recording source: each advance's table, rows, keys-unknown flag and what it named beside them."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def current(self, table_name: str) -> str:
        return "inc:0"

    async def advance(self, table_name: str) -> str:
        raise AssertionError("a recording source is advanced with its change")

    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
        prefixes: list[dict[str, str]] | None = None,
        partition: dict[str, str] | None = None,
    ) -> str:
        self.records.append(
            {
                "table": table_name,
                "rows": None if rows is None else sorted((tuple(row.ids), row.tenant) for row in rows),
                "keys_unknown": keys_unknown,
                "tenant": tenant,
                "bracket": noted_between,
                "prefixes": prefixes,
            }
        )
        return f"inc:{len(self.records)}"


def _filled() -> RangeDb:
    """the window's writes and their neighbours: versions and a gone marker in CA inside it, one before and one after
    it, a version in TX only before it, a run of CA deleted inside it and one before it; the stamped table's rows in
    two buckets inside it, one outside."""
    db = RangeDb()
    db.version("CA", "r1", "ann", _FLOOR + 5)
    db.version("CA", "r1", "bob", _FLOOR + 9, gone=True)
    db.version("CA", "r1", "ann", _FLOOR + 11)  # a second version of one key: named once
    db.version("CA", "r1", "cal", _FLOOR - 1)  # before the window
    db.version("CA", "r1", "dee", _CEILING + 1)  # after it
    db.version("TX", "r1", "eve", _FLOOR - 100)  # a scope no write in the window touched
    db.run_marker("CA", "run7", _FLOOR + 20)
    db.run_marker("CA", "run1", _FLOOR - 2)
    db.stamped("CA", "r2", 3, _FLOOR + 7)
    db.stamped("NV", "r3", 11, _FLOOR + 8, gone=True)
    db.stamped("NV", "r4", 11, _FLOOR - 8)
    return db


def _judged_keyed(tmp_path: Path, query: str) -> list[Any]:
    """the no-whole-reads rule's findings on a versioned table's read, against its (scope, epoch, key) index."""
    statement = re.sub(r"\$\d+", "$1", query.replace(f'"{SCHEMA}".', "").replace(f"{SCHEMA}.", ""))
    (tmp_path / "src").mkdir(exist_ok=True)
    ddl = "\n".join(
        [
            *RESULTS.create_statements(yugabyte=False)[:1],
            f"-- purpose: {_READ}",
            f"CREATE INDEX x ON {VERSIONED} ({SCOPE}, epoch, run_id, candidate);",
        ]
    )
    (tmp_path / "src" / "v001.sql").write_text(ddl.replace('"', ""), encoding="utf-8")
    catalog = collect_schema(tmp_path, (tmp_path / "src",))
    return judge_sql(statement, Reader(catalog, frozenset({_READ})))


def _assert_bounded(db: RangeDb, tmp_path: Path) -> None:
    """every data read of the versioned table binds a scope and the bracket's floor and ceiling, and is keyed; the
    stamped table is read a bucket at a time."""
    versioned = db.data_reads(VERSIONED)
    assert versioned, "the versioned table was read"
    for query, args in versioned:
        assert f't."{SCOPE}" = $1' in query, query
        assert _FLOOR in args and _CEILING in args, args
        assert judge_sql is not None and _judged_keyed(tmp_path, query) == [], query
    stamped = db.data_reads(STAMPED)
    for query, args in stamped:
        assert 't."epoch_bucket" = $1' in query and _FLOOR in args and _CEILING in args, (query, args)
    epochs = db.data_reads(EPOCHS)
    assert epochs and all('t."last_epoch" >= $1' in query for query, _ in epochs), epochs


async def test_the_backstop_announces_a_dead_writer_s_rows_from_the_tables_own_versions(tmp_path: Path) -> None:
    """Flips if a dead writer's lost advance is announced from anything but the tables' versions in its window (the
    old backstop read the ring's notes and the trigger catalog, and a versioned table carries neither): a version or
    gone marker inside the window not named, one outside it named, a key named twice, a run deleted inside the window
    not re-recorded whole by its prefix (or one before it re-recorded), the stamped table's rows in the window not
    named, or a read not bounded to its scope (or bucket) and the window."""
    db = _filled()
    source = _Source()

    done = await announce_window(
        db, generation_source=source, notes_schema=SCHEMA, since=_SINCE, until=_UNTIL, why="recovery"
    )

    assert set(done.advanced) == {VERSIONED, STAMPED} and not done.failed, done
    by_table: dict[str, list[dict[str, Any]]] = {}
    for record in source.records:
        by_table.setdefault(record["table"], []).append(record)
    # the run deleted first, the rows after it: a copy clearing it never removes a row written again
    [whole, keyed] = by_table[VERSIONED]
    assert keyed["rows"] == [(("CA", "r1", "ann"), _TENANT), (("CA", "r1", "bob"), _TENANT)], keyed
    assert not keyed["keys_unknown"]
    assert whole["rows"] is None and whole["prefixes"] == [{SCOPE: "CA", "run_id": "run7"}], whole
    assert whole["tenant"] == _TENANT
    [stamped] = by_table[STAMPED]
    assert stamped["rows"] == [(("CA", "r2"), _TENANT), (("NV", "r3"), _TENANT)], stamped
    assert len(db.data_reads(STAMPED)) == RESTORE_BUCKETS, "the stamped table's 16 ranges, one statement each"
    _assert_bounded(db, tmp_path)


async def test_more_rows_than_a_record_names_are_announced_keys_unknown_and_paged_back_exactly(tmp_path: Path) -> None:
    """Flips if a window of more rows than one record names is not recorded keys unknown with the window as its
    bracket, or if paging that bracket back (the follower's ``l3.noted_keys`` read) misses a key, names one outside it,
    splits a page past its row bound, or stops before the last page."""
    db = RangeDb()
    db.bulk_versions("CA", "big", _MAX_NOTED_ROWS + 1, _FLOOR + 1)
    db.version("CA", "small", "late", _CEILING + 5)
    source = _Source()

    await announce_window(db, generation_source=source, notes_schema=SCHEMA, since=_SINCE, until=_UNTIL, why="recovery")

    [record] = [record for record in source.records if record["table"] == VERSIONED]
    assert record["keys_unknown"] and record["bracket"] == (_SINCE, _UNTIL) and record["tenant"] == _TENANT, record
    reader = PoolNotedKeysReader(db, notes_schema=SCHEMA, tenant_token=_TENANT)
    keys: set[tuple[str, ...]] = set()
    pages = 0
    async for page in noted_key_pages(reader, VERSIONED, (_SINCE, _UNTIL)):
        assert isinstance(page, NotedKeysPage), page
        assert len(page.keys) <= 10_000
        pages += 1
        keys.update(page.keys)
    assert pages == 2, pages
    assert keys == {("CA", "big", f"c{index}") for index in range(_MAX_NOTED_ROWS + 1)}
    _assert_bounded(db, tmp_path)


async def test_a_keys_unknown_page_walks_every_range_by_row_and_byte_bounds_exactly(tmp_path: Path) -> None:
    """Flips if a keys-unknown page reads anything but the tables' versions in its bracket (the old read paged the
    ring's notes): a key inside the bracket missed across pages cut by rows and by bytes, one outside it named, a run
    deleted in it not flagged ``whole_table`` on the first page, another tenant's reader shown a key, or a table that
    carries no epoch answered anything but ``notes_unavailable``."""
    db = _filled()
    seen: list[tuple[str, ...]] = []
    cursor = None
    first = True
    while True:
        page = await noted_keys_page(
            db,
            notes_schema=SCHEMA,
            table=VERSIONED,
            tenant_token=_TENANT,
            noted_between=(_SINCE, _UNTIL),
            cursor=cursor,
            limit=2,
            max_bytes=1 << 20,
        )
        assert isinstance(page, NotedKeysPage), page
        assert page.whole_table is first, "a run deleted in the bracket flags the first page alone"
        first = False
        assert len(page.keys) <= 2
        seen.extend(page.keys)
        if page.next is None:
            break
        cursor = page.next
    assert sorted(seen) == [("CA", "r1", "ann"), ("CA", "r1", "ann"), ("CA", "r1", "bob")], seen

    # a byte bound of one key a page: every key still comes, one a page
    seen = []
    cursor = None
    while True:
        page = await noted_keys_page(
            db,
            notes_schema=SCHEMA,
            table=STAMPED,
            tenant_token=_TENANT,
            noted_between=(_SINCE, _UNTIL),
            cursor=cursor,
            limit=100,
            max_bytes=1,
        )
        assert isinstance(page, NotedKeysPage) and len(page.keys) <= 1, page
        seen.extend(page.keys)
        if page.next is None:
            break
        cursor = page.next
    assert sorted(seen) == [("CA", "r2"), ("NV", "r3")], seen

    other = await noted_keys_page(
        db,
        notes_schema=SCHEMA,
        table=VERSIONED,
        tenant_token=schema_tenant("someone_else"),
        noted_between=(_SINCE, _UNTIL),
        cursor=None,
        limit=100,
        max_bytes=1 << 20,
    )
    assert isinstance(other, NotedKeysPage) and other.keys == () and not other.whole_table, other
    absent = await noted_keys_page(
        db,
        notes_schema=SCHEMA,
        table="no_epoch_here",
        tenant_token=_TENANT,
        noted_between=(_SINCE, _UNTIL),
        cursor=None,
        limit=100,
        max_bytes=1 << 20,
    )
    assert absent == "notes_unavailable"
    _assert_bounded(db, tmp_path)


async def test_a_lost_delta_file_s_keys_are_recovered_from_the_versions_in_its_bracket(tmp_path: Path) -> None:
    """Flips if the delta writer's recovery of a lost file of a commit too big to list reads its keys from anything
    but the table's versions in the record's bracket (it paged the ring's notes): a key missed, one outside the
    bracket written, or the run deleted in it not answered ``whole_table``. Read as the recovery reads them
    (``DeltaFolds``' noted keys): ``noted_key_pages`` over its notes reader, each page's keys as one Arrow batch."""
    db = RangeDb()
    db.version("CA", "r1", "ann", _FLOOR + 5)
    db.version("CA", "r1", "bob", _FLOOR + 6, gone=True)
    db.version("CA", "r1", "cal", _CEILING + 6)
    reader = PoolNotedKeysReader(db, notes_schema=SCHEMA, tenant_token=_TENANT)
    batches: list[pa.Table] = []
    async for page in noted_key_pages(reader, VERSIONED, (_SINCE, _UNTIL)):
        assert isinstance(page, NotedKeysPage) and not page.whole_table, page
        if page.keys:
            batches.append(page.key_batch())

    written = pa.concat_tables(batches)
    assert written.num_rows == 2, written
    assert written.num_columns == 3, written.column_names
    assert sorted(written.column(2).to_pylist()) == ["ann", "bob"]

    db.run_marker("CA", "run9", _FLOOR + 7)
    pages = [page async for page in noted_key_pages(reader, VERSIONED, (_SINCE, _UNTIL))]
    assert isinstance(pages[0], NotedKeysPage) and pages[0].whole_table, pages
    _assert_bounded(db, tmp_path)


class _CountingDb(RangeDb):
    """the range database, counting the rows each statement of the versioned table and of the scope epochs answers."""

    def __init__(self) -> None:
        super().__init__()
        self.rows_read: dict[str, int] = {VERSIONED: 0, EPOCHS: 0}

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        rows = await super().fetch(query, *args)
        for table in self.rows_read:
            if f'"{table}"' in query:
                self.rows_read[table] += len(rows)
        return rows


#: the 5-row commit's stamps lie from here on, inside one millisecond
_COMMIT_FLOOR = _FLOOR + 1_000


@pytest.fixture
def _million() -> _CountingDb:
    """1,000,000 versions over 50 scopes stamped long before a 5-row commit in CA (four versions and a gone marker,
    stamped ``_COMMIT_FLOOR + 3`` to ``+ 9``), then every scope written again later. Built synchronously: the bulk
    inserts are the test's setup, never its loop's work."""
    db = _CountingDb()
    for scope in range(50):
        # 20,000 versions a scope, stamped long before the commit
        db.bulk_versions(f"S{scope:02d}", "old", 20_000, _FLOOR - 10_000_000)
    for at, candidate in zip((3, 4, 6, 8), ("ann", "bob", "cal", "dee"), strict=True):
        db.version("CA", "r1", candidate, _COMMIT_FLOOR + at)
    db.version("CA", "r1", "eve", _COMMIT_FLOOR + 9, gone=True)
    later = ((int(_UNTIL.timestamp() * 1000) + 5_000) << 15) + 1
    for scope in range(50):
        db.version(f"S{scope:02d}", "new", "x", later)
    db.version("CA", "r2", "x", later)
    return db


async def test_a_lost_file_s_bracket_reads_the_commit_s_rows_never_the_table_s_at_a_million_rows(
    tmp_path: Path, _million: _CountingDb
) -> None:
    """Flips if the writer's rebuild of a lost delta file past the log (plan T9) reads its commit's keys by anything
    but the restore index's range of the commit's bracket ``[s_min, s_max]``: a read of the table, of a scope whole, or
    of a range wider than the bracket's milliseconds. A 5-row commit (four versions and a gone marker, in one scope)
    in a table of 1,000,000 other versions over 50 scopes, every scope written again since (so every scope is a range
    the walk opens): the reads answer exactly the commit's 5 rows, one scope epochs row a scope, and every statement
    of the table binds one scope and the bracket and is judged keyed by its ``(scope, epoch, key)`` index.

    Why the bound holds at 1,000,000 on PostgreSQL and YugabyteDB though DuckDB here scans: each statement is
    ``scope = $1 AND epoch >= floor AND epoch <= ceiling`` over that index (the judge holds it to it), so the engine
    touches only the index entries in the bracket, whatever the table's size; the rows a statement answers are the rows
    it touched. DuckDB answers the same rows, and 1,000,000 rows cost it under a second, so the test uses the real
    size.

    The bracket's read is the writer's one read of a commit's keys by its bracket, shared by that rebuild and by the
    owner's write of an owed ``keys`` file of a bracket; it is reached here through the owner's write
    (``DeltaRecreator.confirm_owed``), which reads nothing else for a bracket no cleanup has reached, and the keys it
    read are the file's."""
    db = _million
    s_min, s_max = _COMMIT_FLOOR + 3, _COMMIT_FLOOR + 9
    table = FollowedTable(
        name=VERSIONED,
        key=(SCOPE, "run_id", "candidate"),
        columns=tuple(
            Column(name=name, column_type=kind)
            for name, kind in ((SCOPE, STRING_TYPE), ("run_id", STRING_TYPE), ("candidate", STRING_TYPE))
        ),
        delta_files=True,
    )
    owed = f"{VERSIONED}/fedcba9876543210fedcba9876543210.arrow"
    record = EpochChange(
        table=VERSIONED,
        token="inc:9",
        keys_unknown=True,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="keys",
        delta_file_keys_only=True,
        s_min=s_min,
        s_max=s_max,
    )
    reader = PoolNotedKeysReader(db, notes_schema=SCHEMA, tenant_token=_TENANT)
    # no cleanup floor published: the bracket is whole, so the write reads the bracket's keys and nothing more
    recreator = DeltaRecreator([table], db, _OwedLog(record, None), root=tmp_path, notes=reader)
    db.sent.clear()
    db.rows_read = {VERSIONED: 0, EPOCHS: 0}

    assert await recreator.confirm_owed(VERSIONED, record) == "recreated"

    keys = read_delta_key_rows(tmp_path / owed, state_column=SCOPE, table=VERSIONED).rows
    assert isinstance(keys, pa.Table), keys
    assert sorted(zip(*(keys.column(name).to_pylist() for name in table.key), strict=True)) == [
        ("CA", "r1", name) for name in ("ann", "bob", "cal", "dee", "eve")
    ]
    assert db.rows_read[VERSIONED] == 5, db.rows_read
    # the page reader reads the scopes touched since s_min once (plan T9b; twice until then): the look for a run deleted
    # or a reset in the bracket (whole_changes) and the walk share it; 51 scopes here, never a data row
    assert db.rows_read[EPOCHS] == 51, db.rows_read
    assert len(db.data_reads(EPOCHS)) == 1, "one keyed read of the scope epochs a page"
    versioned = db.data_reads(VERSIONED)
    assert len(versioned) == 51, "one range a scope"
    since_ms, until_ms = s_min >> 15, s_max >> 15
    for query, args in versioned:
        assert f't."{SCOPE}" = $1' in query, query
        assert since_ms << 15 in args and ((until_ms + 1) << 15) - 1 in args, args
        assert _judged_keyed(tmp_path, query) == [], query


class _OwedLog:
    """the epoch log holding one record, an owed keys file known by its bracket; its state names the cleanup floor F
    its owner published (``None``: cleanup removed nothing)."""

    def __init__(self, record: EpochChange, floor: int | None) -> None:
        self.record = record
        self.floor = floor

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.record if token == self.record.token else None

    async def changes_after(self, table_name: str, after: str, upto: str) -> Any:
        raise AssertionError("a bracket's owed file reads no other record")

    async def log_state(self) -> Any:
        return type("State", (), {"cleanup_floor": self.floor})()


@pytest.mark.parametrize(("floor", "partial"), [(None, False), (_COMMIT_FLOOR + 4, True)])
async def test_an_owed_bracket_s_file_reads_the_change_s_rows_never_the_table_s_at_a_million_rows(
    tmp_path: Path, _million: _CountingDb, floor: int | None, partial: bool
) -> None:
    """Flips if the owner's write of an owed ``keys`` file known by its bracket (lost-write recovery's, a restore's)
    reads anything but the restore index's range of ``[s_min, s_max]``: the 5-row change among 1,000,000 versions
    reads exactly its 5 rows. And flips if a bracket cleanup may have reached is written as exact: with the log's
    cleanup floor F above ``s_min``, a key deleted in the bracket may have lost its gone marker, so the file is marked
    partial (a keys reader then treats the table's keys as unknown, never the change's as complete)."""
    db = _million
    s_min, s_max = _COMMIT_FLOOR + 3, _COMMIT_FLOOR + 9
    table = FollowedTable(
        name=VERSIONED,
        key=(SCOPE, "run_id", "candidate"),
        columns=tuple(
            Column(name=name, column_type=kind)
            for name, kind in ((SCOPE, STRING_TYPE), ("run_id", STRING_TYPE), ("candidate", STRING_TYPE))
        ),
        delta_files=True,
    )
    owed = f"{VERSIONED}/0123456789abcdef0123456789abcdef.arrow"
    record = EpochChange(
        table=VERSIONED,
        token="inc:9",
        keys_unknown=True,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="keys",
        delta_file_keys_only=True,
        s_min=s_min,
        s_max=s_max,
    )
    reader = PoolNotedKeysReader(db, notes_schema=SCHEMA, tenant_token=_TENANT)
    recreator = DeltaRecreator([table], db, _OwedLog(record, floor), root=tmp_path, notes=reader)
    db.sent.clear()
    db.rows_read = {VERSIONED: 0, EPOCHS: 0}
    counted = {"table": VERSIONED, "why": "owed_bracket"}
    partial_before = REGISTRY.get_sample_value("delta_file_recreated_partial_total", counted) or 0.0

    assert await recreator.confirm_owed(VERSIONED, record) == "recreated"

    assert db.rows_read[VERSIONED] == 5, db.rows_read
    read = read_delta_key_rows(tmp_path / owed, state_column=SCOPE, table=VERSIONED)
    assert read.confirmed and read.keys_only and read.recreated_partial is partial
    partial_after = REGISTRY.get_sample_value("delta_file_recreated_partial_total", counted) or 0.0
    assert partial_after - partial_before == (1 if partial else 0), "a partial owed file was not counted once"
    assert sorted(read.rows.column("candidate").to_pylist()) == ["ann", "bob", "cal", "dee", "eve"]
    for query, _args in db.data_reads(VERSIONED):
        assert _judged_keyed(tmp_path, query) == [], query


class _CountingStampedDb(RangeDb):
    """the range database, counting the rows each statement of the stamped table answers, and every statement."""

    def __init__(self) -> None:
        super().__init__()
        self.stamped_rows = 0

    async def fetch(self, query: str, *args: Any) -> list[Any]:
        rows = await super().fetch(query, *args)
        if f'"{STAMPED}"' in query:
            self.stamped_rows += len(rows)
        return rows


@pytest.fixture
def _million_stamped() -> _CountingStampedDb:
    """1,000,000 rows of the stamped table over all 16 buckets, stamped long before a 5-row commit in CA (four rows and a
    gone one, stamped ``_COMMIT_FLOOR + 3`` to ``+ 9``), and a later row in every bucket. Built synchronously, as
    :func:`_million` is: on the test's loop the bulk insert held it 0.28 s on a busy host."""
    db = _CountingStampedDb()
    db.bulk_stamped("S", 1_000_000, _FLOOR - 10_000_000)
    for at, (run, bucket) in zip((3, 4, 6, 8), (("a", 1), ("b", 5), ("c", 9), ("d", 13)), strict=True):
        db.stamped("CA", run, bucket, _COMMIT_FLOOR + at)
    db.stamped("CA", "e", 2, _COMMIT_FLOOR + 9, gone=True)
    later = ((int(_UNTIL.timestamp() * 1000) + 5_000) << 15) + 1
    for bucket in range(RESTORE_BUCKETS):
        db.stamped("NV", f"late{bucket}", bucket, later)
    return db


async def test_a_stamped_table_s_bracket_reads_the_commit_s_rows_never_the_table_s_at_a_million_rows(
    tmp_path: Path, _million_stamped: _CountingStampedDb
) -> None:
    """Flips if the writer's bracket read for a stamped table (plan T9b: the read a rebuild past the log and an owed
    ``keys`` file share, ``delta_recreate._bracket_keys``) reads anything but the restore index's 16 bucket ranges of
    the commit's bracket: a read of the table, of a bucket whole, or of a range wider than the bracket's milliseconds.
    A 5-row commit (four rows and one gone row, over four buckets) in a stamped table of 1,000,000 other rows over all
    16 buckets, stamped long before it, and rows written since: exactly the commit's 5 rows read, every statement
    counted.

    Each read, its key and the rows it touches for this five-row change:
    - the catalog's restore declarations (``pg_description``, by the table's name): one statement, no table row;
    - the key columns' types (``pg_attribute``, by the relation and its key's names): one statement, no table row;
    - the table's resets in the bracket (the run-marker table's key: table, the reset scope, epoch range): one
      statement, none found;
    - the 16 ``(epoch_bucket, epoch)`` ranges, one statement a bucket, each ``epoch_bucket = $1 AND epoch`` between
      the bracket's floor and ceiling: 5 rows in all, the commit's; never the 1,000,000.
    A stamped table has no scope epochs: none read."""
    db = _million_stamped
    s_min, s_max = _COMMIT_FLOOR + 3, _COMMIT_FLOOR + 9
    table = FollowedTable(
        name=STAMPED,
        key=(SCOPE, "run_id"),
        columns=tuple(
            Column(name=name, column_type=kind)
            for name, kind in ((SCOPE, STRING_TYPE), ("run_id", STRING_TYPE), ("rows", BIGINT_TYPE))
        ),
        delta_files=True,
    )
    owed = f"{STAMPED}/00112233445566778899aabbccddeeff.arrow"
    record = EpochChange(
        table=STAMPED,
        token="inc:9",
        keys_unknown=True,
        delta_file=owed,
        delta_file_unconfirmed=True,
        delta_file_owed="keys",
        delta_file_keys_only=True,
        s_min=s_min,
        s_max=s_max,
    )
    reader = PoolNotedKeysReader(db, notes_schema=SCHEMA, tenant_token=_TENANT)
    recreator = DeltaRecreator([table], db, _OwedLog(record, None), root=tmp_path, notes=reader)
    db.sent.clear()
    db.stamped_rows = 0

    assert await recreator.confirm_owed(STAMPED, record) == "recreated"

    read = read_delta_key_rows(tmp_path / owed, state_column=SCOPE, table=STAMPED)
    assert read.confirmed and read.keys_only and not read.recreated_partial
    assert sorted(read.rows.column("run_id").to_pylist()) == ["a", "b", "c", "d", "e"]
    assert db.stamped_rows == 5, db.stamped_rows
    stamped = db.data_reads(STAMPED)
    assert len(stamped) == RESTORE_BUCKETS, "one range a bucket"
    since_ms, until_ms = s_min >> 15, s_max >> 15
    for query, args in stamped:
        assert 't."epoch_bucket" = $1' in query, query
        assert since_ms << 15 in args and ((until_ms + 1) << 15) - 1 in args, args
    assert db.data_reads(EPOCHS) == [], "a stamped table has no scope epochs"
    others = [query for query, _ in db.sent if f'"{STAMPED}"' not in query]
    assert len(others) == 3, others
    assert len(db.sent) == RESTORE_BUCKETS + 3, db.sent
