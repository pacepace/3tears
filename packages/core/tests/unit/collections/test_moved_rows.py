"""A file-set delta's rows for the copy tables of one cut (``moved_rows``): the cut's moved keys (real delta files,
read by ``moved_keys`` in a real worker) looked up by key in a copy at night size (1,000,000 rows over 51 scope
parts, each saying it is in key order, as the copy's writers mark them), in the same worker pool.

The contract, counted, never timed: rows taken are the moved keys' found rows; key values compared stay within 3tears'
bound (keys x (ceil(log2(rows + 1)) + 1) x key columns, a part); parts mapped are the moved scope's alone; the output
is exactly the contract's schema; a key gone from the copy is a delete; a row whose delta named only some columns
comes out whole; newest-rows rows carry ``locator value``; unscoped and shared keys go to their own cuts only; an unknown-verdict table,
an unmarked part and a table not in its rule's shape each cannot advance by their keys, the others still read; nothing is held between
calls. The read is 3tears' own job (``shared_copy.keyed_reads_job``), one for the cut's tables, the keys lent from the
moved keys' result (0 bytes handed) and the cut's trim its step.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from prometheus_client import REGISTRY
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.delta_files import TableDelta
from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, SegmentRows
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.shared_copy import ROWS, ChangePage, KeyedRefusal, SharedCopyBackend, ruled_schema
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import JobResult, Parts, SharedArrowPool, SharedArrowStore

from threetears.core.collections import moved_rows as moved_rows_module
from threetears.core.collections.moved_keys import JobPool, KeysVerdict, MovedKeys, UnknownReason, moved_keys
from threetears.core.collections.moved_rows import CopyAt, MovedRows, RowsVerdict, TableCounts, moved_rows
from threetears.core.collections.cut_update_costs import MeasuringPool

from packages.core.tests.unit.collections import copy_hooks
from packages.core.tests.unit.collections.moved_keys_world import (
    MovedLog,
    NIGHT_ROWS,
    NamedAsks,
    RESULTS_TABLE,
    SCOPES,
    SCOPE_COLUMN,
    SHARED,
    UNSCOPED,
    prefixes_said,
    results_commit,
    written_file,
)
from packages.core.tests.unit.collections.moved_rows_world import (
    BINS_TABLE,
    LSF_TABLE,
    NightCopy,
    PART_RULES,
    RACES_TABLE,
    RESULTS_SCHEMA,
    SCHEMAS,
    SET_TABLES,
    SOURCES,
    copy_columns,
    key_ordered,
    lsf_delta,
    lsf_part,
    order_said,
    races_delta,
    results_delta,
    results_part,
    search_bound,
)


def _spec(cut: str) -> FileSetSpec:
    """a cut of the set as its files are written: each table's columns typed as the copy types them."""
    return FileSetSpec(
        set_name="items",
        cut=cut,
        tables={
            table: FileSetTable(
                schema=pa.schema([SCHEMAS[table].field(column) for column in columns]), key=key, kind="newest"
            )
            for table, (columns, key) in SET_TABLES.items()
        },
    )


@pytest.fixture(scope="module")
def night_parts() -> dict[str, pa.Table]:
    """the night's results table as the copy holds it: 1,000,000 rows over 51 scope parts (the scope of row ``n`` is
    the ``n % 51``-th, as ``test_moved_keys``' night), in key order and saying so; and a few unscoped rows under
    ``US``."""
    parts = {
        scope: key_ordered(results_part(scope, np.arange(at, NIGHT_ROWS, len(SCOPES))), PART_RULES[RESULTS_TABLE].key)
        for at, scope in enumerate(SCOPES)
    }
    parts[UNSCOPED] = key_ordered(results_part(UNSCOPED, np.arange(0, 10)), PART_RULES[RESULTS_TABLE].key)
    return parts


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=4 << 30)


@pytest.fixture
async def pool(store: SharedArrowStore) -> AsyncIterator[SharedArrowPool]:
    """one worker process over the copy's store, the jobs' modules preloaded (as the compute workers')."""
    made = SharedArrowPool(
        store,
        workers=1,
        private_bytes=1 << 30,
        name="moved-rows-test",
        preload=("threetears.core.collections.moved_keys", "threetears.core.collections.moved_rows"),
    )
    yield made
    await made.close()


@pytest.fixture
def copy(store: SharedArrowStore, night_parts: dict[str, pa.Table]) -> NightCopy:
    return NightCopy(store, night_parts)


def _bins_delta(
    rows: Sequence[tuple[str, int]],
    *,
    clears: Sequence[dict[str, str]] = (),
    deletes: Sequence[tuple[str, int]] = (),
) -> TableDelta:
    columns = (
        Column(name=SCOPE_COLUMN, column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="amount", column_type=BIGINT_TYPE),
    )
    delta = TableDelta(name=BINS_TABLE, types=rail_arrow_types(columns), key=(SCOPE_COLUMN, "geo_id"))
    if clears:
        delta.clears(clears)
    if rows:
        delta.arrow(
            pa.table(
                {
                    SCOPE_COLUMN: [s for s, _ in rows],
                    "geo_id": pa.array([g for _, g in rows], pa.int64()),
                    "amount": pa.array([0] * len(rows), pa.int64()),
                }
            ),
            [SCOPE_COLUMN, "geo_id", "amount"],
        )
    if deletes:
        delta.deletes(list(deletes))
    return delta


class _Moves:
    """the cut's commits since its position, as the writer wrote them: an epoch log and delta files."""

    def __init__(self, root: Path, lists: ProcessWorkers) -> None:
        self.root = root
        self.lists = lists
        self.log = MovedLog()
        self.start = {table: self.log.add(table, rows=[ChangedRow(ids=["x"])]) for table in SOURCES}
        self.written = 0

    def commit(self, table: str, delta: TableDelta) -> None:
        self.written += 1
        self.log.commit(table, written_file(self.root, delta, f"v{self.written}"))

    async def keys(self, pool: JobPool) -> MovedKeys:
        # the writer's fold lists each commit in its table's durable list, as it does after each commit
        self.log.fold(self.root)
        head = self.log.head()
        return await moved_keys(
            pool,
            self.log,
            list(SOURCES.values()),
            self.start,
            dict.fromkeys(SOURCES, head),
            self.root,
            list_workers=self.lists,
            asks=NamedAsks(),
        )


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in."""
    made = ProcessWorkers(workers=1, name="delta-list-test")
    yield made
    await made.close()


@pytest.fixture
def moves(tmp_path: Path, lists: ProcessWorkers) -> _Moves:
    return _Moves(tmp_path / "delta", lists)


async def _rows(pool: JobPool, moved: MovedKeys, cut: str, copy: NightCopy, version: str | None = None) -> MovedRows:
    at = copy.at(version)
    with copy.store.lease(at.version):
        return await moved_rows(pool, moved, _spec(cut), at)


def _close(*held: MovedKeys | MovedRows) -> None:
    for each in held:
        if isinstance(each, MovedRows):
            each.close()
        elif each.segment is not None:
            each.segment.close()


def _contract_schema(table: str) -> pa.Schema:
    """the file-set table's schema as the data contract declares it: its columns, as the copy types them."""
    columns, _key = SET_TABLES[table]
    return pa.schema([SCHEMAS[table].field(column) for column in columns])


async def test_five_moved_keys_in_one_scope_take_five_rows_from_that_scopes_part_alone(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if the lookup is the table's or the scope's size and not the move's: 5 keys moved in VA (whose
    delta carried only the key columns) against 1,000,000 rows in 51 scope parts map VA's part alone, compare
    within the binary search's bound, take 5 rows and emit them whole, in the contract's schema."""
    va = SCOPES.index("VA")
    geo = [va + len(SCOPES) * n for n in (3, 70, 500, 9_000, 19_000)]
    moves.commit(RESULTS_TABLE, results_delta([("VA", g) for g in geo]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[RESULTS_TABLE]
        assert table.verdict is RowsVerdict.DELTA and table.why is None
        counts = table.counts
        print(f"5 keys at night size: {counts}")  # noqa: T201
        assert counts.keys_asked == 5 and counts.taken == 5 and counts.parts_mapped == 1
        assert counts.compared <= search_bound(5, night_parts["VA"].num_rows, 2)
        assert counts.upserts == 5 and counts.deletes == 0 and counts.emitted == 5 and not counts.located
        assert table.deletes is None and table.upserts is not None
        upserts = table.upserts.rows
        assert upserts.schema.equals(_contract_schema(RESULTS_TABLE))
        # whole: the copy's values, though the delta named the key columns alone
        assert upserts.column("geo_id").equals(pa.chunked_array([pa.array(geo, pa.int64())]))
        assert upserts.column("amount").equals(pa.chunked_array([pa.array([g * 3 for g in geo], pa.int64())]))
        assert pc.all(pc.equal(upserts["upload_timestamp"], "2026-11-03 23:00:00+00")).as_py()
        # no other table moved: none looked up, nothing read
        assert all(rows.tables[name].counts.keys_asked == 0 for name in (LSF_TABLE, BINS_TABLE, RACES_TABLE))
        assert rows.taken == 5 and rows.parts_mapped == 1 and rows.emitted == 5
    finally:
        _close(rows, moved)


async def test_a_moved_key_gone_from_the_copy_is_a_delete(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a key the copy no longer holds is dropped (a reader would keep a deleted row): a delete, its key
    columns alone in the deletes. Each absent key is one the range deleted (a key the range wrote and the copy past it
    does not hold is refused, never a delete: :func:`test_a_written_key_the_copy_past_it_does_not_hold_refuses_the_cut`)."""
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 7)]))
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 1_000_000_007)]))
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 1_000_000_007)]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[RESULTS_TABLE]
        assert table.counts.keys_asked == 3 and table.counts.upserts == 1 and table.counts.deletes == 2
        assert table.upserts is not None and table.deletes is not None
        # VA is the 51st scope: 50 is VA's (50 % 51), 7 is S07's, so gone from VA
        assert table.upserts.rows.column("geo_id").equals(pa.chunked_array([pa.array([50], pa.int64())]))
        deletes = table.deletes.rows
        assert deletes.schema.names == [SCOPE_COLUMN, "geo_id"]
        assert sorted(zip(deletes[SCOPE_COLUMN].to_pylist(), deletes["geo_id"].to_pylist(), strict=True)) == [
            ("VA", 7),
            ("VA", 1_000_000_007),
        ]
    finally:
        _close(rows, moved)


async def test_newest_rows_carry_located_from_the_copy(pool: SharedArrowPool, copy: NightCopy, moves: _Moves) -> None:
    """Flips if an newest-rows row is emitted without its ``locator value`` (the copy's own column; no delta file carries it)."""
    moves.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S"), ("IL", 1, "IL-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[LSF_TABLE]
        assert table.counts.taken == 1 and table.counts.parts_mapped == 1
        assert table.upserts is not None
        upserts = table.upserts.rows
        assert upserts.schema.equals(_contract_schema(LSF_TABLE))
        assert upserts["located"].to_pylist() == ["located:VA-S"]
        # the copy's estimate, not the delta's
        assert upserts["estimate"].to_pylist() == [0.4]
    finally:
        _close(rows, moved)


async def test_unscoped_and_shared_keys_go_to_their_own_cuts_only(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a row held under ``US`` or a shared table's key reaches a scope's cut (a reader of one scope would get
    unscoped rows), or a scope's prefix clear reaches another scope's cut."""
    moves.commit(RESULTS_TABLE, results_delta([("US", 3), ("VA", 50)], clears=[{SCOPE_COLUMN: "IL"}]))
    moves.commit(BINS_TABLE, _bins_delta([("US", 6), ("VA", 99)]))
    # the copy holds no (VA, 99): the range deleted it again
    moves.commit(BINS_TABLE, _bins_delta([], deletes=[("VA", 99)]))
    moved = await moves.keys(pool)
    scope = await _rows(pool, moved, "VA", copy)
    unscoped = await _rows(pool, moved, UNSCOPED, copy)
    shared = await _rows(pool, moved, SHARED, copy)
    illinois = await _rows(pool, moved, "IL", copy)
    try:
        assert scope.tables[RESULTS_TABLE].counts.keys_asked == 1
        assert scope.tables[BINS_TABLE].counts.keys_asked == 0 and scope.tables[BINS_TABLE].upserts is None
        assert (
            prefixes_said(scope.tables[RESULTS_TABLE].prefixes) == ()
            and prefixes_said(scope.tables[RESULTS_TABLE].unsplit) == ()
        )
        assert prefixes_said(illinois.tables[RESULTS_TABLE].prefixes) == ({SCOPE_COLUMN: "IL"},)
        us = unscoped.tables[RESULTS_TABLE]
        assert us.counts.keys_asked == 1 and us.upserts is not None
        assert us.upserts.rows[SCOPE_COLUMN].to_pylist() == ["US"] and us.upserts.rows["geo_id"].to_pylist() == [3]
        assert unscoped.tables[BINS_TABLE].counts.keys_asked == 0
        bins = shared.tables[BINS_TABLE]
        assert bins.counts.keys_asked == 2 and bins.counts.upserts == 1 and bins.counts.deletes == 1
        assert bins.upserts is not None and bins.upserts.rows["geo_id"].to_pylist() == [6]
        assert shared.tables[RESULTS_TABLE].counts.keys_asked == 0
    finally:
        _close(scope, unscoped, shared, illinois, moved)


async def test_each_cleared_prefix_goes_to_the_cuts_it_names_lent_where_the_moved_keys_wrote_it(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a cleared prefix reaches a cut it does not name or misses one it does, or reaches the writer other than
    lent from the moved keys' result: a prefix naming a scope goes to that scope's cut alone; one naming no scope (a
    clear by locator value, on a table keyed without its scope) to every scope's cut and the unscoped cut, where the copy cleared
    its rows whatever their scope, never the shared cut (no row of a table filed by scope is there); a shared table's to
    the shared cut alone; and no cut reads the copy for a clear."""
    moves.commit(RESULTS_TABLE, results_delta([], clears=[{SCOPE_COLUMN: "IL"}, {SCOPE_COLUMN: "US"}]))
    moves.commit(RACES_TABLE, races_delta([], clears=[{"item_key": "VA-G"}]))
    moves.commit(BINS_TABLE, _bins_delta([], clears=[{SCOPE_COLUMN: "US"}]))
    moved = await moves.keys(pool)
    cuts = {cut: await _rows(pool, moved, cut, copy) for cut in ("VA", "IL", UNSCOPED, SHARED)}
    try:
        said = {
            cut: {
                name: (prefixes_said(table.prefixes), prefixes_said(table.unsplit))
                for name, table in rows.tables.items()
                if table.cleared
            }
            for cut, rows in cuts.items()
        }
        located = ((), ({"item_key": "VA-G"},))
        assert said == {
            "VA": {RACES_TABLE: located},
            "IL": {RESULTS_TABLE: (({SCOPE_COLUMN: "IL"},), ()), RACES_TABLE: located},
            UNSCOPED: {RESULTS_TABLE: (({SCOPE_COLUMN: "US"},), ()), RACES_TABLE: located},
            SHARED: {BINS_TABLE: (({SCOPE_COLUMN: "US"},), ())},
        }
        for rows in cuts.values():
            assert rows.parts_mapped == 0, "a clear read the copy"
            for table in rows.tables.values():
                for cleared in table.cleared:
                    assert isinstance(cleared, SegmentRows) and cleared.segment is moved.segment
                    assert cleared.rows.num_rows == table.prefixes_cleared == 1
        racing = cuts["IL"].tables[RACES_TABLE].cleared[0]
        assert isinstance(racing, SegmentRows) and racing.rows.to_pylist() == [{"item_key": "VA-G"}]
    finally:
        _close(*cuts.values(), moved)


async def test_a_located_keyed_table_reads_through_its_locator_and_says_so(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a table keyed without its scope is not looked up through its locator, or its locator is read past
    3tears' bound (each locator part searched by value: keys x (ceil(log2(rows + 1)) + 1) summed over the locator's
    parts, counted in :attr:`TableCounts.located`), or a locator value the copy holds under another scope is upserted into
    this one: it is a delete here."""
    moves.commit(RACES_TABLE, races_delta([("VA-G", "VA"), ("MOVED", "VA"), ("GONE", "VA")]))
    # the copy holds no GONE: the range deleted it again
    moves.commit(RACES_TABLE, races_delta([], deletes=["GONE"], deleted_in="VA"))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[RACES_TABLE]
        assert table.verdict is RowsVerdict.DELTA and table.why is None
        counts = table.counts
        print(f"locator table: {counts}")  # noqa: T201
        assert counts.keys_asked == 3
        # the locator: a part a scope (IL, VA), two locator values each
        assert 0 < counts.located <= sum(search_bound(3, 2, 1) for _ in ("IL", "VA")) == 18
        # VA-G in VA's part, MOVED in Illinois'; GONE in no part
        assert counts.parts_mapped == 2 and counts.taken == 2
        # one key searched in each of the two parts mapped, two rows each
        assert counts.compared <= 2 * search_bound(1, 2, 1)
        assert counts.upserts == 1 and counts.deletes == 2
        assert table.upserts is not None and table.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert table.deletes is not None
        assert sorted(table.deletes.rows["item_key"].to_pylist()) == ["GONE", "MOVED"]
        assert table.deletes.rows.schema.names == ["item_key"]
    finally:
        _close(rows, moved)


async def test_a_delete_marker_naming_no_scope_reaches_every_scope_cut_by_the_copys_word_and_not_the_unscoped(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a scope-less delete marker on a locator value-keyed table is looked up in the unscoped cut, or skipped by a
    scope's cut: each scope cut asks it through the locator and the copy's word decides (gone: a delete; held under
    this scope: an upsert; held under another: a delete here)."""
    columns = (Column(name="item_key", column_type=STRING_TYPE), Column(name=SCOPE_COLUMN, column_type=STRING_TYPE))
    # a writer that does not record the scope on its markers: no scope column declared
    delta = TableDelta(name=RACES_TABLE, types=rail_arrow_types(columns), key=("item_key",))
    delta.arrow(pa.table({"item_key": ["VA-G"], SCOPE_COLUMN: ["VA"]}), ["item_key", SCOPE_COLUMN])
    delta.deletes([("GONE",), ("MOVED",)])
    moves.commit(RACES_TABLE, delta)
    moved = await moves.keys(pool)
    virginia = await _rows(pool, moved, "VA", copy)
    illinois = await _rows(pool, moved, "IL", copy)
    unscoped = await _rows(pool, moved, UNSCOPED, copy)
    try:
        va = virginia.tables[RACES_TABLE]
        assert va.counts.keys_asked == 3
        assert va.upserts is not None and va.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert va.deletes is not None and sorted(va.deletes.rows["item_key"].to_pylist()) == ["GONE", "MOVED"]
        il = illinois.tables[RACES_TABLE]
        assert il.counts.keys_asked == 2
        assert il.upserts is not None and il.upserts.rows["item_key"].to_pylist() == ["MOVED"]
        assert il.deletes is not None and il.deletes.rows["item_key"].to_pylist() == ["GONE"]
        us = unscoped.tables[RACES_TABLE]
        assert us.counts.keys_asked == 0 and us.upserts is None and us.deletes is None
    finally:
        _close(virginia, illinois, unscoped, moved)


async def test_an_unknown_verdict_table_is_returned_untouched_as_one_that_cannot_advance(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a table whose moved keys are unknown (a reset in its range) is looked up as a delta, or makes another
    table one that cannot advance."""
    moves.log.add(RESULTS_TABLE, whole_table=True, reason=RESET_REASON)
    moves.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    assert moved.tables[RESULTS_TABLE].verdict is KeysVerdict.UNKNOWN
    rows = await _rows(pool, moved, "VA", copy)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE and results.why == "reset"
        assert results.reason is UnknownReason.RESET
        assert results.moved is moved.tables[RESULTS_TABLE]
        assert results.upserts is None and results.deletes is None and results.counts.keys_asked == 0
        assert rows.tables[LSF_TABLE].verdict is RowsVerdict.DELTA and rows.tables[LSF_TABLE].counts.taken == 1
    finally:
        _close(rows, moved)


async def test_a_part_not_marked_in_key_order_makes_its_table_one_that_cannot_advance(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a part whose writer did not say it is in key order is searched anyway, read another way, or makes
    another table one that cannot advance: the refusal is named."""
    unmarked = copy.publish(
        {
            RESULTS_TABLE: Parts(
                ruled_schema(RESULTS_SCHEMA, PART_RULES[RESULTS_TABLE]),
                {"VA": night_parts["VA"].replace_schema_metadata(None)},
            )
        },
        base=copy.version,
    )
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50)]))
    moves.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy, unmarked)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE
        assert results.why is not None and "PartNotInKeyOrderError" in results.why
        assert results.reason is KeyedRefusal.PART_NOT_IN_KEY_ORDER
        assert results.upserts is None and results.deletes is None and results.counts.taken == 0
        assert rows.tables[LSF_TABLE].verdict is RowsVerdict.DELTA and rows.tables[LSF_TABLE].counts.taken == 1
    finally:
        _close(rows, moved)


async def test_a_table_not_in_its_rules_shape_cannot_advance_and_the_other_tables_are_still_read(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a table the copy holds in another shape than its rule names (one whole part where the rule cuts it a
    part a scope: 3tears' ``MisshapenTableError``) fails the whole cut, breaks the worker pool, or is answered with its
    keys absent (deletes of rows the copy holds) or as a delta at all: it is that table's typed verdict, the refusal
    named, and the cut's other tables are read as ever, by the same pool."""
    whole = key_ordered(pa.concat_tables([night_parts["VA"], night_parts["S07"]]), PART_RULES[RESULTS_TABLE].key)
    misshapen = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {"all": whole})},
        base=copy.version,
    )
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50)]))
    moves.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    counted = {"table": RESULTS_TABLE, "reason": "misshapen_table"}
    refused_before = REGISTRY.get_sample_value("moved_rows_cannot_advance_total", counted) or 0.0
    rows = await _rows(pool, moved, "VA", copy, misshapen)
    refused = (REGISTRY.get_sample_value("moved_rows_cannot_advance_total", counted) or 0.0) - refused_before
    # the whole part dropped, the scope parts back
    recut = copy.publish(
        {RESULTS_TABLE: Parts(copy_columns(RESULTS_TABLE), {**night_parts, "all": None})},
        base=misshapen,
    )
    again = await _rows(pool, moved, "VA", copy, recut)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE
        assert results.why is not None and results.why.startswith("MisshapenTableError: ")
        assert results.reason is KeyedRefusal.MISSHAPEN_TABLE
        assert refused == 1, "the refusal was not counted once in moved_rows_cannot_advance_total"
        assert results.upserts is None and results.deletes is None, "never answered absent, never a delete"
        assert results.counts == TableCounts()
        lsf = rows.tables[LSF_TABLE]
        assert lsf.verdict is RowsVerdict.DELTA and lsf.counts.taken == 1 and lsf.upserts is not None
        # the pool is whole: the same cut read again over the copy re-cut to its rule's shape is a delta
        assert (
            again.tables[RESULTS_TABLE].verdict is RowsVerdict.DELTA and again.tables[RESULTS_TABLE].counts.taken == 1
        )
    finally:
        _close(rows, again, moved)


async def test_nothing_is_held_between_two_calls(pool: SharedArrowPool, copy: NightCopy, moves: _Moves) -> None:
    """Flips if a call keeps anything for the next (rows, keys, a cache) or answers from it: the same keys asked twice
    cost the same and answer the same; a newer copy's rows are read afresh."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 101)]))
    # the newer copy below holds no (VA, 101): the range deleted it (the older copy still holds it: an upsert there)
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 101)]))
    moved = await moves.keys(pool)
    first = await _rows(pool, moved, "VA", copy)
    second = await _rows(pool, moved, "VA", copy)
    newer = copy.publish(
        {
            RESULTS_TABLE: Parts(
                copy_columns(RESULTS_TABLE),
                {"VA": key_ordered(results_part("VA", np.array([50])), PART_RULES[RESULTS_TABLE].key)},
            )
        },
        base=copy.version,
    )
    third = await _rows(pool, moved, "VA", copy, newer)
    try:
        one, two = first.tables[RESULTS_TABLE], second.tables[RESULTS_TABLE]
        assert one.counts == two.counts and one.counts.taken == 2
        assert one.upserts is not None and two.upserts is not None
        assert one.upserts.rows.equals(two.upserts.rows)
        assert len(first.segments) == len(second.segments) == 1
        assert first.segments[0].name != second.segments[0].name
        three = third.tables[RESULTS_TABLE]
        assert three.counts.upserts == 1 and three.counts.deletes == 1
        assert three.deletes is not None and three.deletes.rows["geo_id"].to_pylist() == [101]
    finally:
        _close(first, second, third, moved)


async def test_a_cuts_tables_are_read_in_one_job_their_keys_lent_and_nothing_handed(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a cut's moved tables are read one job a table (and a trimmed table a second job), or their keys are
    handed (copied by the serving process) rather than lent from the moved keys' result: three tables moved in
    VA, the locator value-keyed one trimmed, are one job and 0 bytes handed, each table's answer as before."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 101)]))
    moves.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S")]))
    moves.commit(RACES_TABLE, races_delta([("VA-G", "VA"), ("MOVED", "VA")]))
    moved = await moves.keys(pool)
    measured = MeasuringPool(pool)
    at = copy.at()
    with copy.store.lease(at.version):
        rows = await moved_rows(measured, moved, _spec("VA"), at)
    try:
        # measured 2026-12-02: 1 job and 0 bytes handed, where one job a table and one for the locator value-keyed table's trim
        # were 4 jobs and 3 hand-offs of the cut's keys (67 bytes here, printed below: each a file the serving process
        # wrote, every key byte copied once more)
        assert len(measured.jobs) == 1, "one job for the cut's tables"
        assert measured.bytes_handed == 0, "the keys are lent where the moved keys' job wrote them"
        assert len(rows.segments) == 1
        assert rows.tables[RESULTS_TABLE].counts.upserts == 2 and rows.tables[LSF_TABLE].counts.upserts == 1
        located = rows.tables[RACES_TABLE]
        assert located.upserts is not None and located.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert located.deletes is not None and located.deletes.rows["item_key"].to_pylist() == ["MOVED"]
        assert {segment for table in rows.tables.values() for segment in _segments_of(table)} == set(rows.segments)
        # what one job a table handed: each table's cut keys, the copy's key columns, copied by the serving process
        handed = 0
        for name in (RESULTS_TABLE, LSF_TABLE, RACES_TABLE):
            keys = moved.tables[name].of_cut("VA")
            assert keys is not None
            handed += keys.select(list(PART_RULES[name].key)).nbytes
        print(f"one job, 0 bytes handed; one job a table handed {handed} bytes in 4 jobs")  # noqa: T201
    finally:
        _close(rows, moved)


#: the pieces both jobs' results are written in, shrunk for the split read below: a cut's 6,000 moved keys (about
#: 130 KB) and their rows pass it many times over, as dev replay 17's 26-minute range's one state's keys (17,314,809
#: bytes) passed the 16 MiB piece
_SMALL_PIECE: Final = 32 << 10


class _SmallPieces:
    """the worker pool, each job whose caller asks its result in pieces (``result_pieces``) given pieces of
    :data:`_SMALL_PIECE` instead: the same jobs and reads, past one piece at a test's size. A job asking no pieces is
    run as asked, so a read that stopped asking them reads back one file and fails the parts asserted below."""

    def __init__(self, pool: SharedArrowPool) -> None:
        self._pool = pool

    async def run(
        self,
        job: Callable[..., Any],
        *args: Any,
        read: bool | str = True,
        result_pieces: int | None = None,
        tables: Mapping[str, Any] | None = None,
        result_grow_to: int | None = None,
    ) -> JobResult:
        pieces = None if result_pieces is None else min(result_pieces, _SMALL_PIECE)
        grow_to = None if result_grow_to is None or pieces is None else max(pieces, result_grow_to)
        return await self._pool.run(job, *args, read=read, result_pieces=pieces, tables=tables, result_grow_to=grow_to)


async def test_a_cuts_keys_and_rows_past_one_piece_are_written_in_parts_and_read_back_as_the_same_rows(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a cut's moved keys or found rows that pass one piece of their job's result fail the set's read (dev
    replay 17: ``ResultFileTooBigError: table 't1k42' needs 17314809 bytes, more than one piece of 16777216 bytes``
    failed every cut of 11 report sets at every move for the rest of the night, each later range longer), or if the
    parts read back are not exactly the rows one file held: 6,000 keys moved in VA, read once with the jobs' pieces
    as they are (each table one file) and once with the pieces shrunk to 32 KiB, give the same keys and the same
    upserts in the same order, the shrunk read's tables each in several parts, every part within a piece."""
    va = SCOPES.index("VA")
    moves.commit(RESULTS_TABLE, results_delta([("VA", va + len(SCOPES) * n) for n in range(6_000)]))
    whole_keys = await moves.keys(pool)
    whole = await _rows(pool, whole_keys, "VA", copy)
    small = _SmallPieces(pool)
    split_keys = await moves.keys(small)
    split = await _rows(small, split_keys, "VA", copy)
    try:
        keys_whole, keys_split = whole_keys.tables[RESULTS_TABLE], split_keys.tables[RESULTS_TABLE]
        assert keys_whole.verdict is keys_split.verdict is KeysVerdict.KNOWN
        cut_whole, cut_split = keys_whole.of_cut("VA"), keys_split.of_cut("VA")
        assert cut_whole is not None and cut_split is not None and cut_whole.num_rows == 6_000
        assert cut_split.equals(cut_whole), "the keys read back from parts are the one file's, in its order"
        assert keys_split.cut_names == keys_whole.cut_names
        upserts_whole = whole.tables[RESULTS_TABLE].upserts
        upserts_split = split.tables[RESULTS_TABLE].upserts
        assert upserts_whole is not None and upserts_split is not None
        assert upserts_whole.rows.num_rows == 6_000
        assert upserts_split.rows.equals(upserts_whole.rows), "the rows read back from parts are the one file's"
        assert whole.tables[RESULTS_TABLE].counts == split.tables[RESULTS_TABLE].counts
        # the whole read's tables are one file each; the shrunk read's in parts, each part's file within a piece
        assert split_keys.segment is not None and whole_keys.segment is not None
        (keys_name,) = keys_split.names_of_cut("VA")
        assert keys_name not in whole_keys.segment.parts and upserts_whole.table not in upserts_whole.segment.parts
        for segment, name in ((split_keys.segment, keys_name), (upserts_split.segment, upserts_split.table)):
            held = segment.parts[name]
            assert len(held.names) > 1, f"{name} is written in parts"
            sizes = [(segment.files[f"{name}@{part}"]).stat().st_size for part in held.names]
            assert max(sizes) <= _SMALL_PIECE, f"{name}'s parts each within a piece: {sizes}"
    finally:
        _close(whole, whole_keys, split, split_keys)


#: the newest-rows table re-ruled by the backend: each scope's runs in tiers, where the copy cut it a part a scope
_LSF_BY_RUN = PartRule(LSF_TABLE, PART_RULES[LSF_TABLE].key, scope_column=SCOPE_COLUMN, run_column="run_id")


async def test_a_table_the_backend_re_ruled_is_read_by_the_rule_its_version_recorded(
    store: SharedArrowStore, pool: SharedArrowPool, moves: _Moves
) -> None:
    """Flips if a cut's table is read by the copy's backend's rule of the moment (``CopyAt.rules``), not the rule its
    version's parts were cut by (``shared_copy.recorded_rule``): after ``use_rules`` tiers the newest-rows table and
    before any change re-cuts it, the read is refused (``MisshapenTableError``: a part a scope read as tiers) and the
    table cannot advance, where it must answer its moved keys' rows, a key the copy does not hold a delete, at the
    cost of the one part the moved scope holds."""
    backend = SharedCopyBackend(
        store,
        {LSF_TABLE: SCHEMAS[LSF_TABLE]},
        {LSF_TABLE: PART_RULES[LSF_TABLE]},
        merges=copy_hooks.MergesNone(),
        preload=(copy_hooks.__name__,),
    )
    try:
        await backend.apply([ChangePage(ROWS, LSF_TABLE, lsf_part(scope)) for scope in ("VA", "IL")])
        backend.use_rules({LSF_TABLE: _LSF_BY_RUN})
        moves.commit(LSF_TABLE, lsf_delta([("VA", 2, "VA-S"), ("VA", 9, "VA-G")]))
        # the copy holds no (VA, 9, VA-G): the range deleted it again
        moves.commit(LSF_TABLE, lsf_delta([], deletes=[("VA", 9, "VA-G")]))
        moved = await moves.keys(pool)
        current = store.current
        assert current is not None
        # the window: the backend tiers the table, the version still holds a part a scope
        at = CopyAt(root=str(store.root), version=current.name, rules=backend.rules, schemas=SCHEMAS)
        assert at.rules[LSF_TABLE] == _LSF_BY_RUN
        with store.lease(at.version):
            rows = await moved_rows(pool, moved, _spec("VA"), at)
        try:
            table = rows.tables[LSF_TABLE]
            assert table.verdict is RowsVerdict.DELTA and table.why is None, table.why
            assert table.counts.upserts == 1 and table.counts.deletes == 1 and table.counts.parts_mapped == 1
            assert table.upserts is not None and table.upserts.rows["estimate"].to_pylist() == [0.4]
            assert table.deletes is not None and table.deletes.rows["run_id"].to_pylist() == [9]
        finally:
            _close(rows, moved)
    finally:
        await backend.close()


async def test_a_table_its_version_records_no_rule_for_cannot_advance_and_the_others_are_still_read(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a table whose version records no rule its parts were cut by (published whole by something other than
    a copy's writer) is read by the rule handed in, answered absent, or fails the cut: it is that table's typed
    verdict, the lookup's refusal (``shared_copy._UnrecordedRuleError``) named, and the cut's other tables read."""
    unruled = copy.publish(
        {RESULTS_TABLE: Parts(order_said(RESULTS_SCHEMA, PART_RULES[RESULTS_TABLE].key), dict(night_parts))},
        base=copy.version,
    )
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50)]))
    moves.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy, unruled)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE
        assert results.why is not None and results.why.startswith("_UnrecordedRuleError: "), results.why
        assert results.reason is KeyedRefusal.UNRECORDED_RULE
        assert results.upserts is None and results.deletes is None and results.counts == TableCounts()
        lsf = rows.tables[LSF_TABLE]
        assert lsf.verdict is RowsVerdict.DELTA and lsf.counts.taken == 1 and lsf.upserts is not None
    finally:
        _close(rows, moved)


async def test_an_empty_table_its_version_records_no_rule_for_is_read_as_a_ruled_empty_table(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a table that holds no part and records no rule (a consumer's first version, every table published
    empty before the copy's writer cut it) cannot advance (``_UnrecordedRuleError``): with no part there is nothing a
    rule could mis-read. It is read as nothing held, no row moved in and every moved key answered absent, exactly as
    the same empty table recording its rule is read (same deletes, same counts: no part mapped)."""
    emptied = {scope: None for scope in ("VA", "IL")}
    lsf_key = PART_RULES[LSF_TABLE].key
    moves.commit(LSF_TABLE, lsf_delta([("VA", 1, "VA-G"), ("VA", 2, "VA-S")]))
    # the emptied copy holds neither: the range deleted them again
    moves.commit(LSF_TABLE, lsf_delta([], deletes=[("VA", 1, "VA-G"), ("VA", 2, "VA-S")]))
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50)]))
    moved = await moves.keys(pool)
    unruled = copy.publish({LSF_TABLE: Parts(order_said(SCHEMAS[LSF_TABLE], lsf_key), emptied)}, base=copy.version)
    rows = await _rows(pool, moved, "VA", copy, unruled)
    # the same version, the table's rule recorded with its columns, no part held
    ruled = copy.publish({LSF_TABLE: Parts(copy_columns(LSF_TABLE), {})}, base=unruled)
    held = await _rows(pool, moved, "VA", copy, ruled)
    try:
        lsf, ruled_lsf = rows.tables[LSF_TABLE], held.tables[LSF_TABLE]
        assert lsf.verdict is RowsVerdict.DELTA and lsf.why is None, lsf.why
        assert lsf.upserts is None and lsf.counts.taken == 0 and lsf.counts.parts_mapped == 0
        assert lsf.counts == ruled_lsf.counts and lsf.counts.deletes == 2
        assert lsf.deletes is not None and ruled_lsf.deletes is not None
        assert lsf.deletes.rows.equals(ruled_lsf.deletes.rows, check_metadata=True)
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.DELTA and results.counts.taken == 1
    finally:
        _close(rows, held, moved)


def _segments_of(table: Any) -> list[Any]:
    return [each.segment for each in (table.upserts, table.deletes) if each is not None]


async def test_the_moved_keys_result_is_lent_never_closed_and_one_closed_too_soon_is_refused(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if the stage closes the moved keys' result it was lent (its caller closes it, after the writer has the
    rows), keeps its own result open past :meth:`MovedRows.close`, or reads with a lender already closed: the lender is
    still open and lendable after the stage returns and after its rows are closed; the stage's one result is closed by
    its close; and a moved keys' result closed before the stage is refused before any job runs."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50)]))
    moved = await moves.keys(pool)
    assert moved.segment is not None
    names = moved.tables[RESULTS_TABLE].names_of_cut("VA")
    rows = await _rows(pool, moved, "VA", copy)
    try:
        (own,) = rows.segments
        assert moved.segment.lend(names).tables == names, "the stage closed the result it was lent"
        rows.close()
        with pytest.raises(ValueError, match="is closed"):
            own.lend(own.tables)
        assert moved.segment.lend(names).tables == names, "closing the rows closed the lender"
        assert moved.tables[RESULTS_TABLE].rows is not None and moved.tables[RESULTS_TABLE].rows.num_rows == 1
    finally:
        _close(rows, moved)
    measured = MeasuringPool(pool)
    at = copy.at()
    with copy.store.lease(at.version), pytest.raises(ValueError, match="is closed"):
        await moved_rows(measured, moved, _spec("VA"), at)
    assert measured.jobs == (), "a job ran with its lender closed"


# -- a source every cut reads (``MovedSource.every_cut``) ---------------------------------------------------------------


async def _keys_read_as(pool: SharedArrowPool, moves: _Moves, flagged: frozenset[str]) -> MovedKeys:
    """the moves read with the ``flagged`` tables declared as sources every cut reads."""
    moves.log.fold(moves.root)
    head = moves.log.head()
    sources = [replace(source, every_cut=table in flagged) for table, source in SOURCES.items()]
    return await moved_keys(
        pool,
        moves.log,
        sources,
        moves.start,
        dict.fromkeys(SOURCES, head),
        moves.root,
        list_workers=moves.lists,
        asks=NamedAsks(),
    )


async def test_a_source_every_cut_reads_gives_each_cut_the_copys_rows_whatever_their_scope(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a cut taking a source every cut reads trims its rows by scope (a ``US`` or IL row asked by VA's cut
    would be written there as a delete, and VA's derived data would lose it), reads more than the moved keys' own
    parts, or the copy's word stops deciding upsert or delete: an upsert under ``US`` and a key the copy does not hold
    (results, keyed with its scope), and an upsert of IL's on the locator-keyed table, both flagged. VA's cut and the
    unscoped cut each take the ``US`` row and the IL row as upserts and the absent key as a delete, reading the ``US``
    and IL parts alone; the shared cut reads nothing. Unflagged, VA's cut reads none of them."""
    moves.commit(RESULTS_TABLE, results_delta([(UNSCOPED, 3), (UNSCOPED, 1_000_000_009)]))
    # the copy holds no (US, 1_000_000_009): the range deleted it again
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[(UNSCOPED, 1_000_000_009)]))
    moves.commit(RACES_TABLE, races_delta([("IL-G", "IL")]))
    moved = await _keys_read_as(pool, moves, frozenset({RESULTS_TABLE, RACES_TABLE}))
    plain = await _keys_read_as(pool, moves, frozenset())
    virginia = await _rows(pool, moved, "VA", copy)
    unscoped = await _rows(pool, moved, UNSCOPED, copy)
    shared = await _rows(pool, moved, SHARED, copy)
    alone = await _rows(pool, plain, "VA", copy)
    try:
        for cut, rows in (("VA", virginia), (UNSCOPED, unscoped)):
            results = rows.tables[RESULTS_TABLE]
            assert results.counts.keys_asked == 2 and results.counts.parts_mapped == 1, cut
            assert results.upserts is not None and results.deletes is not None, cut
            assert results.upserts.rows[SCOPE_COLUMN].to_pylist() == [UNSCOPED], cut
            assert results.upserts.rows["geo_id"].to_pylist() == [3], cut
            assert results.deletes.rows["geo_id"].to_pylist() == [1_000_000_009], cut
            races = rows.tables[RACES_TABLE]
            assert races.counts.keys_asked == 1 and races.deletes is None, cut
            assert races.upserts is not None and races.upserts.rows["item_key"].to_pylist() == ["IL-G"], cut
            assert races.upserts.rows[SCOPE_COLUMN].to_pylist() == ["IL"], cut
        assert shared.tables[RESULTS_TABLE].counts.keys_asked == 0
        assert shared.tables[RACES_TABLE].counts.keys_asked == 0
        assert alone.tables[RESULTS_TABLE].counts.keys_asked == 0 and alone.tables[RACES_TABLE].counts.keys_asked == 0
    finally:
        _close(virginia, unscoped, shared, alone, moved, plain)


# -- a key the change wrote that the copy past it does not hold: refused, never a delete ----------------------------------


def _refusals(table: str) -> float:
    return REGISTRY.get_sample_value("moved_rows_written_absent_total", {"table": table}) or 0.0


async def test_a_written_key_the_copy_past_it_does_not_hold_refuses_the_cut(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a key the range's change wrote, absent from the copy the range reaches, is written as a delete (the
    reports fault: a key spelled otherwise in the change file than in the copy, every written row shipped as a delete
    and the page showed zero rows as current): the advance raises ``WrittenKeysAbsentError`` naming the table, the cut,
    the range and the count, never a key's value, and counts it once."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 1_000_000_007), ("VA", 1_000_000_058)]))
    moved = await moves.keys(pool)
    before = _refusals(RESULTS_TABLE)
    try:
        with pytest.raises(RuntimeError) as raised:
            await _rows(pool, moved, "VA", copy)
        refused = raised.value
        assert isinstance(refused, moved_rows_module.WrittenKeysAbsentError), repr(refused)
        held = moved.tables[RESULTS_TABLE]
        assert (refused.table, refused.cut, refused.absent) == (RESULTS_TABLE, "VA", 2)
        assert (refused.start, refused.upto) == (held.start, held.upto)
        assert "1000000007" not in str(refused) and "1_000_000_007" not in str(refused), "a key's value was said"
        assert "How to fix" in str(refused)
        assert _refusals(RESULTS_TABLE) - before == 1
    finally:
        _close(moved)


async def test_a_key_the_range_wrote_then_deleted_or_cleared_ships_a_delete_and_is_never_refused(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a key the range wrote and a later change of the same range deleted (its last word a delete) or cleared
    (a prefix over it), which the copy past both rightly does not hold, is refused: it is a delete, as ever."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 1_000_000_007), ("IL", 1_000_000_011)]))
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 1_000_000_007)]))
    moves.commit(RESULTS_TABLE, results_commit([], clears=[{SCOPE_COLUMN: "IL"}]))
    moved = await moves.keys(pool)
    before = _refusals(RESULTS_TABLE)
    virginia = await _rows(pool, moved, "VA", copy)
    illinois = await _rows(pool, moved, "IL", copy)
    try:
        va = virginia.tables[RESULTS_TABLE]
        assert va.verdict is RowsVerdict.DELTA and va.counts.upserts == 1 and va.counts.deletes == 1
        assert va.deletes is not None and va.deletes.rows["geo_id"].to_pylist() == [1_000_000_007]
        il = illinois.tables[RESULTS_TABLE]
        assert il.verdict is RowsVerdict.DELTA and il.counts.deletes == 1
        assert il.deletes is not None and il.deletes.rows["geo_id"].to_pylist() == [1_000_000_011]
        assert prefixes_said(il.prefixes) == ({SCOPE_COLUMN: "IL"},)
        assert _refusals(RESULTS_TABLE) == before
    finally:
        _close(virginia, illinois, moved)


async def test_a_key_of_another_cut_never_refuses_this_one(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a cut refuses for a key that is not its own: a key written in IL that the copy does not hold is IL's
    cut's to refuse, never VA's (VA's cut does not ask it); and a locator-keyed row written under VA that the copy holds
    under IL (found, not absent) is a delete in VA's cut, as ever."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("IL", 1_000_000_011)]))
    moves.commit(RACES_TABLE, races_delta([("VA-G", "VA"), ("MOVED", "VA")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.DELTA and results.counts.keys_asked == 1 and results.deletes is None
        races = rows.tables[RACES_TABLE]
        assert races.deletes is not None and races.deletes.rows["item_key"].to_pylist() == ["MOVED"]
        with pytest.raises(moved_rows_module.WrittenKeysAbsentError) as raised:
            await _rows(pool, moved, "IL", copy)
        assert (raised.value.table, raised.value.cut, raised.value.absent) == (RESULTS_TABLE, "IL", 1)
    finally:
        _close(rows, moved)


async def test_a_key_no_file_vouches_for_or_named_under_two_scopes_is_never_refused(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if an absent key whose written word no file vouches for is refused: one in a file the writer recreated
    from L3 (its flags L3's at the recreate, which may be past the copy), and a locator-keyed key the range names under
    two scopes (written in VA, then in IL, then deleted in IL: the copy holds it nowhere, and its VA row's last word
    says written). Each is a delete."""
    moves.written += 1
    moves.log.commit(
        RESULTS_TABLE,
        written_file(moves.root, results_delta([("VA", 1_000_000_007)]), f"v{moves.written}", recreated=True),
    )
    moves.commit(RACES_TABLE, races_delta([("GONE", "VA")]))
    moves.commit(RACES_TABLE, races_delta([("GONE", "IL")]))
    moves.commit(RACES_TABLE, races_delta([], deletes=["GONE"], deleted_in="IL"))
    moved = await moves.keys(pool)
    before = _refusals(RESULTS_TABLE) + _refusals(RACES_TABLE)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.deletes is not None and results.deletes.rows["geo_id"].to_pylist() == [1_000_000_007]
        races = rows.tables[RACES_TABLE]
        assert races.deletes is not None and races.deletes.rows["item_key"].to_pylist() == ["GONE"]
        assert _refusals(RESULTS_TABLE) + _refusals(RACES_TABLE) == before
    finally:
        _close(rows, moved)


async def test_a_range_stopped_short_of_the_copy_never_refuses(
    pool: SharedArrowPool, copy: NightCopy, moves: _Moves
) -> None:
    """Flips if a key written in a range that stopped short of the copy's position (a later record not readable yet)
    is refused: a change past the stop, which the copy holds and the cut has not read, may have deleted it. It is a
    delete, as before the guard, and the cut reaches the stop."""
    moves.commit(RESULTS_TABLE, results_delta([("VA", 50), ("VA", 1_000_000_007)]))
    moves.commit(RESULTS_TABLE, results_commit([], deletes=[("VA", 1_000_000_007)]))
    moves.log.missing.add(moves.log.seq)
    moved = await moves.keys(pool)
    assert moved.tables[RESULTS_TABLE].stopped_why is not None, "the range did not stop short"
    rows = await _rows(pool, moved, "VA", copy)
    try:
        results = rows.tables[RESULTS_TABLE]
        assert results.verdict is RowsVerdict.DELTA and results.counts.deletes == 1
        assert results.deletes is not None and results.deletes.rows["geo_id"].to_pylist() == [1_000_000_007]
    finally:
        _close(rows, moved)
