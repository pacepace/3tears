"""Every scope a stamped write's rows name is touched before its COMMIT by 3tears itself, so a restore hears it.

A restore finds the scopes changed since X by the scope epochs table's ``last_epoch`` alone (``table_restore``). Before
this, that held only while every writer that wrote scope value ``v`` also touched ``scope_prefix + v``: a write that
touched fewer states than it wrote was missed by the restore, silently, and the scrub could not see it. Now the store's
one stamped-write path (``broker_generation.stamped_send``) reads the distinct scopes off the rows it sends, by Arrow on
the building thread, and the transaction they join raises each one's ``last_epoch`` to its highest stamp just before
its COMMIT, one statement for all of them; a versioned write on a connection no transaction holds is refused. A load
touches its file's scopes in a transaction of its own before its rows.

The L3 here is a stand-in that applies the touch statement to its scope epochs rows (``GREATEST``, as the database
does) and keeps the versions copied; the restore half reads them through ``test_table_restore``'s stand-in.
"""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]
import pytest

from packages.core.tests.unit.collections.restore_pool import (
    EPOCHS as _EPOCHS,
    RESULTS as _RESULTS,
    RING as _RING,
    SCOPE as _SCOPE,
    TABLE as _TABLE,
    RestorePool as _Pool,
    lost_log as _lost_log,
    restored_records as _restored_records,
)
from threetears.core.arrow_distinct import distinct_scopes
from threetears.core.backends import arrow_copy
from threetears.core.backends.protocol import LoadFile
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.collections.log_keeper import LogKeeper
from threetears.core.ddl.row_epoch import (
    EPOCH_COLUMN,
    UntouchedScopesError,
    declared_versions,
    epoch_wall_ms,
    next_epoch,
    restore_declaration,
    restore_floor,
)
from threetears.core.exceptions import DataLayerUnavailableError


class _L3:
    """an asyncpg-shaped connection and pool: the scope epochs table's ``last_epoch`` by scope, raised by the touch
    statement as the database raises it, and every version copied, each with the transaction that committed it."""

    def __init__(self) -> None:
        #: scope -> last_epoch, of the scope epochs table
        self.last_epoch: dict[str, int] = {}
        #: every version copied, a dict a row
        self.rows: list[dict[str, Any]] = []
        #: each statement and its arguments, in order
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        #: what each committed transaction held, in order: "touch" and "rows"
        self.commits: list[list[str]] = []
        self._open: list[str] = []

    @asynccontextmanager
    async def transaction(self, **_: Any) -> AsyncIterator[None]:
        self._open = []
        yield
        self.commits.append(self._open)

    async def execute(self, query: str, *args: Any) -> str:
        self.statements.append((query, args))
        if "SET last_epoch" in query:
            stamp, scopes = args
            for scope in scopes:
                self.last_epoch[scope] = max(self.last_epoch.get(scope, 0), stamp)
            self._open.append("touch")
        return "INSERT 0 1"

    async def copy_records_to_table(self, table_name: str, *, records: Any, columns: Any, **_: Any) -> str:
        self.rows.extend(dict(zip(columns, record, strict=True)) for record in records)
        self._open.append("rows")
        return f"COPY {len(records)}"

    def touches(self) -> list[tuple[Any, ...]]:
        return [args for query, args in self.statements if "SET last_epoch" in query]

    @asynccontextmanager
    async def _acquire(self) -> AsyncIterator[_L3]:
        yield self

    def acquire(self) -> Any:
        return self._acquire()


def _store(l3: _L3) -> SqlL3Backend:
    store = SqlL3Backend(l3)
    store.register_schema(_TABLE, _RESULTS)
    return store


def _versions(states: list[str], epoch: int, *, runs: int = 1) -> list[dict[str, Any]]:
    return [
        {_SCOPE: state, "run_id": f"r{run}", "candidate": f"c{state}{run}", "votes": run, EPOCH_COLUMN: epoch + run}
        for state in states
        for run in range(runs)
    ]


async def test_a_writer_that_touches_no_scope_still_has_every_scope_its_rows_name_touched_and_restored() -> None:
    """Flips if a stamped write whose writer touched none of the scopes its rows name leaves any of them without its
    highest stamp as ``last_epoch`` at its COMMIT, or if a restore of a lost log then misses that scope's versions (the
    old code touched only what ``ScopeEpochs.touch`` was told, here nothing, and the restore read no scope at all)."""
    l3 = _L3()
    epoch = next_epoch()
    rows = _versions(["CA", "NV"], epoch)
    async with CallerTransaction(l3):
        # the writer "forgets": no ScopeEpochs.touch for either state
        await _store(l3).copy_many(_TABLE, rows, max_rows=100, max_bytes=1 << 20, conn=l3, append=True)

    # a restore of a lost log hears both states' versions, through last_epoch alone
    _bus, source, lost = await _lost_log()
    # the restore runs a second after the write by the write's own stamp, never by this test's clock: the process's epoch
    # clock never goes back, so an earlier test that ran on a later clock, or observed a later stamp, leaves it ahead
    written = datetime.fromtimestamp(epoch_wall_ms(epoch) / 1000, UTC)
    now = written + timedelta(seconds=1)
    mark_at = now - timedelta(minutes=1)
    pool = _Pool(lost, now, [{"log_incarnation": lost, "seq": 0, "at": mark_at, "id": 1}])
    pool.scopes = sorted(l3.last_epoch.items())
    pool.versions = [
        (row[_SCOPE], row["run_id"], row["candidate"], row[EPOCH_COLUMN], bool(row.get("gone", False)))
        for row in l3.rows
    ]
    assert restore_floor(int(mark_at.timestamp() * 1000)) <= epoch
    await LogKeeper(pool, schema=_RING, log=source).run_pass()
    records = [record for record in await _restored_records(source) if record.table == _TABLE]
    # the restore writes one keys-unknown record a changed table, and finds the table changed by last_epoch alone: an
    # untouched scope leaves it no record at all
    assert len(records) == 1, f"the restore hears the table the write changed, through last_epoch: {records}"
    [record] = records
    assert record.keys_unknown and record.restored and record.noted_between is not None, record
    since, until = record.noted_between
    assert since <= written <= until, "its bracket holds the write's stamp, so a follower pages the write's keys"
    assert l3.last_epoch == {"state:CA": epoch, "state:NV": epoch}, "every scope the rows name, at the highest stamp"
    assert l3.commits == [["rows", "touch"]], "touched in the rows' own transaction, before its COMMIT"


async def test_a_versioned_write_no_transaction_holds_is_refused_before_anything_is_sent() -> None:
    """Flips if a stamped write of a versioned table is sent on a connection no transaction holds to touch its scopes
    in before its COMMIT (the old code sent it, and no scope was ever touched)."""
    l3 = _L3()
    with pytest.raises(UntouchedScopesError, match="joins no transaction"):
        await _store(l3).copy_many(
            _TABLE, _versions(["CA"], next_epoch()), max_rows=100, max_bytes=1 << 20, conn=l3, append=True
        )
    assert l3.rows == [] and l3.statements == []


async def test_a_5000_row_write_of_50_scopes_touches_each_scope_once_in_one_statement() -> None:
    """Flips if a transaction's touch costs more than one statement and one index entry a scope: 5,000 rows of 50 states
    written in five pages, and ScopeEpochs.touch naming some of the same states, must send one touch naming the 50."""
    l3 = _L3()
    states = [f"S{index:02d}" for index in range(50)]
    epoch = next_epoch()
    rows = _versions(states, epoch, runs=100)
    assert len(rows) == 5000
    async with CallerTransaction(l3) as transaction:
        transaction.touch_scopes(_EPOCHS, [f"state:{state}" for state in states[:10]])
        for start in range(0, len(rows), 1000):
            await _store(l3).copy_many(
                _TABLE, rows[start : start + 1000], max_rows=1000, max_bytes=1 << 24, conn=l3, append=True
            )
    [(stamp, scopes)] = l3.touches()
    assert stamp == epoch + 99, "the transaction's highest stamp"
    assert scopes == sorted(f"state:{state}" for state in states)


@pytest.mark.loop_timing
def test_the_scopes_of_5000_rows_are_found_by_arrow_in_well_under_a_millisecond_a_page() -> None:
    """Flips if finding a page's distinct scopes stops being an Arrow pass (a Python step a row would be ~10x this)."""
    values = pa.array([f"S{index % 50:02d}" for index in range(5000)])
    distinct_scopes(values, "state:")
    started = time.perf_counter()
    for _ in range(20):
        found = distinct_scopes(values, "state:")
    each_ms = (time.perf_counter() - started) * 1000 / 20
    assert len(found) == 50 and found[0] == "state:S00"
    assert each_ms < 5.0, f"{each_ms:.3f} ms to find 50 scopes in 5,000 rows"


def test_the_old_path_reexports_the_moved_distinct_scopes_as_the_same_object() -> None:
    """Flips if ``threetears.core.backends.arrow_copy`` stops re-exporting ``distinct_scopes`` from its new home
    (``threetears.core.arrow_distinct``, 0.97.0) as the very same function: code importing the old path (the hub, an
    older consumer) would break or run a second copy."""
    assert arrow_copy.distinct_scopes is distinct_scopes
    assert "distinct_scopes" in arrow_copy.__all__


async def test_a_direct_load_touches_its_files_scopes_in_the_transaction_of_its_first_rows(tmp_path: Path) -> None:
    """Flips if a load of a versioned table commits rows before the scopes they name are touched with the load's stamp
    (the old code touched none: a restore missed every loaded state), or touches them anywhere but in the transaction
    that commits its first rows, once (the touch once took a transaction of its own before them: one more each file)."""
    l3 = _L3()
    epoch = next_epoch()
    sink = io.BytesIO()
    rows = [{_SCOPE: state, "run_id": "r1", "candidate": f"c{state}", "votes": 1} for state in ("TX", "AZ", "TX")]
    rows[2]["candidate"] = "cTX2"
    pq.write_table(pa.Table.from_pylist(rows), sink)
    path = tmp_path / "file.parquet"
    path.write_bytes(sink.getvalue())
    await _store(l3).load_files(
        _TABLE,
        [LoadFile(url=path.as_uri(), rows=3)],
        columns=[_SCOPE, "run_id", "candidate", "votes"],
        constants={EPOCH_COLUMN: epoch},
        rows_per_transaction=2,
        timeout_ms=10_000,
    )
    assert l3.last_epoch == {"state:AZ": epoch, "state:TX": epoch}
    assert l3.commits[0] == ["rows", "touch"] and all(commit == ["rows"] for commit in l3.commits[1:]), l3.commits


async def test_a_direct_loads_files_that_fit_one_transaction_commit_in_it_with_one_touch(tmp_path: Path) -> None:
    """Flips if a load's files whose rows fit ``rows_per_transaction`` take more than one transaction, or touch their
    scopes more than once or outside it (the old code: a touch transaction and a copy transaction each file)."""
    l3 = _L3()
    epoch = next_epoch()
    files = []
    for number, states in enumerate((("TX", "AZ"), ("AZ", "NV"), ("TX", "NV"))):
        sink = io.BytesIO()
        rows = [{_SCOPE: state, "run_id": f"r{number}", "candidate": "c", "votes": 1} for state in states]
        pq.write_table(pa.Table.from_pylist(rows), sink)
        path = tmp_path / f"file{number}.parquet"
        path.write_bytes(sink.getvalue())
        files.append(LoadFile(url=path.as_uri(), rows=2))
    result = await _store(l3).load_files(
        _TABLE,
        files,
        columns=[_SCOPE, "run_id", "candidate", "votes"],
        constants={EPOCH_COLUMN: epoch},
        rows_per_transaction=6,
        timeout_ms=10_000,
    )
    assert [file.rows_loaded for file in result.files] == [2, 2, 2] and len(l3.rows) == 6
    assert l3.commits == [["rows", "touch"]], l3.commits
    assert l3.last_epoch == {"state:AZ": epoch, "state:NV": epoch, "state:TX": epoch}


class _RefusingL3(_L3):
    """:class:`_L3` whose first ``refusals`` touches are refused as YugabyteDB refuses one that lost every re-run of its
    own, the transaction's rows gone with it; ``later``, the copies after the first commit are refused instead."""

    def __init__(self, refusals: int, *, later: bool = False) -> None:
        super().__init__()
        self.refusals = refusals
        self.later = later

    @asynccontextmanager
    async def transaction(self, **options: Any) -> AsyncIterator[None]:
        held = len(self.rows)
        try:
            async with super().transaction(**options):
                yield
        except BaseException:
            del self.rows[held:]
            raise

    async def execute(self, query: str, *args: Any) -> str:
        if "SET last_epoch" in query and not self.later:
            self._refuse()
        return await super().execute(query, *args)

    async def copy_records_to_table(self, table_name: str, *, records: Any, columns: Any, **options: Any) -> str:
        if self.later and self.commits:
            self._refuse()
        return await super().copy_records_to_table(table_name, records=records, columns=columns, **options)

    def _refuse(self) -> None:
        if self.refusals > 0:
            self.refusals -= 1
            raise asyncpg.SerializationError(
                "could not serialize access due to concurrent update (yb_max_query_layer_retries set to 60 are exhausted)"
            )


async def _load_two_transactions(l3: _L3, tmp_path: Path, epoch: int) -> int:
    """load one file of three rows, two a transaction; the rows it says it loaded."""
    sink = io.BytesIO()
    rows = [{_SCOPE: "TX", "run_id": "r1", "candidate": f"c{number}", "votes": 1} for number in range(3)]
    pq.write_table(pa.Table.from_pylist(rows), sink)
    path = tmp_path / "file.parquet"
    path.write_bytes(sink.getvalue())
    result = await _store(l3).load_files(
        _TABLE,
        [LoadFile(url=path.as_uri(), rows=3)],
        columns=[_SCOPE, "run_id", "candidate", "votes"],
        constants={EPOCH_COLUMN: epoch},
        rows_per_transaction=2,
        timeout_ms=10_000,
    )
    return result.row_count


async def test_a_load_whose_touch_yugabytedb_refuses_with_a_conflict_runs_that_transaction_again_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a load on a direct pool raises the conflict YugabyteDB asks its client to retry (a scope every writer
    stamps at once: 40001 once its own re-runs are spent), or runs anything but the refused transaction again: its rows
    are committed once each, beside their touch. The old code raised the first refusal, the load stopped."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    l3 = _RefusingL3(refusals=2)
    epoch = next_epoch()
    assert await _load_two_transactions(l3, tmp_path, epoch) == 3
    assert l3.commits == [["rows", "touch"], ["rows"]], l3.commits
    assert sorted(row["candidate"] for row in l3.rows) == ["c0", "c1", "c2"], "each row committed once"
    assert l3.last_epoch == {"state:TX": epoch}


@pytest.mark.parametrize(
    ("later", "committed"), [(False, []), (True, [["rows", "touch"]])], ids=["its_first_transaction", "a_later_one"]
)
async def test_a_load_refused_every_time_is_no_error_that_asks_to_run_the_load_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: bool, committed: list[list[str]]
) -> None:
    """Flips if a load whose every run is refused answers as though it loaded, keeps running it, or raises the conflict
    itself: a load commits as it goes, so its caller must not take the refusal of one transaction for the load's."""
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    l3 = _RefusingL3(refusals=100, later=later)
    with pytest.raises(DataLayerUnavailableError, match="could not serialize access .*40001"):
        await _load_two_transactions(l3, tmp_path, next_epoch())
    assert (l3.commits, len(l3.rows)) == (committed, 2 * len(committed)), (l3.commits, l3.rows)
    assert l3.refusals == 95, "five runs of the one transaction, then the refusal"


def test_a_versioned_tables_declaration_reads_back_from_its_index_comment() -> None:
    """Flips if what the hub reads off a versioned table's (scope, epoch) index comment is not the table's own scope
    column, scope epochs table and prefix (the broker touches a load's scopes by it), or a comment that is none reads
    as one."""
    assert _RESULTS.row_epoch is not None
    comment = restore_declaration(_RESULTS.row_epoch, tuple(_RESULTS.pk_columns), (), ("schema", None))
    assert declared_versions(comment) == _RESULTS.row_epoch
    assert declared_versions(None) is None and declared_versions('{"other": 1}') is None
    assert declared_versions("not json") is None
