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

import json
import math
from collections.abc import AsyncIterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest
from threetears.core.arrow_keys import KEY_ORDER_MARK
from threetears.core.collections.copy_parts import Locator, PartRule
from threetears.core.collections.delta_files import TableDelta
from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow
from threetears.core.collections.file_sets import FileSetSpec, FileSetTable, SegmentRows
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.shared_copy import INDEX_PREFIXES
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import Parts, SharedArrowPool, SharedArrowStore

from threetears.core.collections.moved_keys import KeysVerdict, MovedKeys, MovedSource, moved_keys
from threetears.core.collections.moved_rows import CopyAt, MovedRows, RowsVerdict, TableCounts, moved_rows
from threetears.core.collections.cut_update_costs import MeasuringPool

from .test_moved_keys import _NIGHT_ROWS, _RULE, _SCOPES, _SHARED, _UNSCOPED, _Asks, _Log, _results, _said, _write

_SCOPE: Final = "scope_code"
_RESULTS: Final = "results"
_LSF: Final = "newest_rows"
_BINS: Final = "bins"
_RACES: Final = "located"

_RESULTS_SCHEMA: Final = pa.schema(
    [
        (_SCOPE, pa.string()),
        ("geo_id", pa.int64()),
        ("amount", pa.int64()),
        ("upload_timestamp", pa.string()),
        ("noise", pa.string()),
    ]
)
_LSF_SCHEMA: Final = pa.schema(
    [
        (_SCOPE, pa.string()),
        ("run_id", pa.int64()),
        ("item_key", pa.string()),
        ("estimate", pa.float64()),
        ("located", pa.string()),
    ]
)
_BINS_SCHEMA: Final = pa.schema([(_SCOPE, pa.string()), ("geo_id", pa.int64()), ("amount", pa.int64())])
_RACES_SCHEMA: Final = pa.schema([("item_key", pa.string()), (_SCOPE, pa.string()), ("amount", pa.int64())])
_SCHEMAS: Final = {_RESULTS: _RESULTS_SCHEMA, _LSF: _LSF_SCHEMA, _BINS: _BINS_SCHEMA, _RACES: _RACES_SCHEMA}

_RULES: Final = {
    _RESULTS: PartRule(_RESULTS, (_SCOPE, "geo_id"), scope_column=_SCOPE),
    _LSF: PartRule(_LSF, (_SCOPE, "run_id", "item_key"), scope_column=_SCOPE),
    _BINS: PartRule(_BINS, (_SCOPE, "geo_id"), scope_column=_SCOPE),
    # keyed by its locator value alone, which names one scope: its key's part is found through its locator
    _RACES: PartRule(_RACES, ("item_key",), scope_column=_SCOPE, locator="item_key"),
}

#: each table of the set: the columns its files hold (in order, typed as the copy types them), its key, and its
#: merge
_TABLES: Final = {
    _RESULTS: (("geo_id", _SCOPE, "upload_timestamp", "amount"), (_SCOPE, "geo_id")),
    _LSF: ((_SCOPE, "run_id", "item_key", "located", "estimate"), (_SCOPE, "run_id", "item_key")),
    _BINS: ((_SCOPE, "geo_id", "amount"), (_SCOPE, "geo_id")),
    _RACES: (("item_key", _SCOPE, "amount"), ("item_key",)),
}
#: each source as the pass reads it: a locator-keyed table with its locator, so a clear by located value is filed
#: under its scope's cut when the range's keys say it; the shared table's keys go to the shared cut
_SOURCES: Final = {
    table: MovedSource(
        table=table,
        key=key,
        scope_column=_SCOPE,
        shared=table == _BINS,
        locator=_RULES[table].locator,
        cuts=_RULE,
    )
    for table, (_columns, key) in _TABLES.items()
}


def _spec(cut: str) -> FileSetSpec:
    """a cut of the set as its files are written: each table's columns typed as the copy types them."""
    return FileSetSpec(
        set_name="items",
        cut=cut,
        tables={
            table: FileSetTable(
                schema=pa.schema([_SCHEMAS[table].field(column) for column in columns]), key=key, kind="newest"
            )
            for table, (columns, key) in _TABLES.items()
        },
    )


#: a locator part's order: its value column, as the copy's writer sorts and marks it
_LOCATED_KEY: Final = (Locator().located.schema.names[0],)


def _marked(rows: pa.Table, key: Sequence[str]) -> pa.Table:
    """rows in key order, saying so as the copy's writers do (``arrow_keys.KEY_ORDER_MARK``)."""
    ordered = rows.sort_by([(column, "ascending") for column in key]).combine_chunks()
    return ordered.replace_schema_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def _order_said(schema: pa.Schema, key: Sequence[str]) -> pa.Schema:
    return schema.with_metadata({KEY_ORDER_MARK: json.dumps(list(key)).encode()})


def _results_part(scope: str, geo: np.ndarray) -> pa.Table:
    count = len(geo)
    return pa.table(
        {
            _SCOPE: pa.array(np.full(count, scope), pa.string()),
            "geo_id": pa.array(geo, pa.int64()),
            "amount": pa.array(geo * 3, pa.int64()),
            "upload_timestamp": pa.repeat(pa.scalar("2026-11-03 23:00:00+00"), count),
            "noise": pa.repeat(pa.scalar("x"), count),
        },
        schema=_RESULTS_SCHEMA,
    )


@pytest.fixture(scope="module")
def night_parts() -> dict[str, pa.Table]:
    """the night's results table as the copy holds it: 1,000,000 rows over 51 scope parts (the scope of row ``n`` is
    the ``n % 51``-th, as ``test_moved_keys``' night), in key order and saying so; and a few unscoped rows under
    ``US``."""
    parts = {
        scope: _marked(_results_part(scope, np.arange(at, _NIGHT_ROWS, len(_SCOPES))), _RULES[_RESULTS].key)
        for at, scope in enumerate(_SCOPES)
    }
    parts[_UNSCOPED] = _marked(_results_part(_UNSCOPED, np.arange(0, 10)), _RULES[_RESULTS].key)
    return parts


def _lsf_part(scope: str) -> pa.Table:
    offices = [f"{scope}-G", f"{scope}-S"]
    return pa.table(
        {
            _SCOPE: [scope] * 4,
            "run_id": pa.array([1, 1, 2, 2], pa.int64()),
            "item_key": offices * 2,
            "estimate": pa.array([0.1, 0.2, 0.3, 0.4], pa.float64()),
            # the copy's own column, computed as each row is written (``tables.with_race``)
            "located": [f"located:{office}" for office in offices * 2],
        },
        schema=_LSF_SCHEMA,
    )


def _races_part(scope: str, offices: Sequence[str]) -> pa.Table:
    return pa.table(
        {
            "item_key": list(offices),
            _SCOPE: [scope] * len(offices),
            "amount": pa.array(range(len(offices)), pa.int64()),
        },
        schema=_RACES_SCHEMA,
    )


class _Copy:
    """the pod's copy: versions of a shared store, every table a part a scope, each part in key order."""

    def __init__(self, store: SharedArrowStore, night: Mapping[str, pa.Table]) -> None:
        self.store = store
        self.made = 0
        by_scope = {"VA": _races_part("VA", ["VA-G", "VA-H"]), "IL": _races_part("IL", ["IL-G", "MOVED"])}
        locator = Locator()
        for rows in by_scope.values():
            locator = locator.extended(_RULES[_RACES], rows)
        located = locator.located
        self.version = self.publish(
            {
                _RESULTS: Parts(_order_said(_RESULTS_SCHEMA, _RULES[_RESULTS].key), dict(night)),
                _LSF: Parts(
                    _order_said(_LSF_SCHEMA, _RULES[_LSF].key),
                    {scope: _marked(_lsf_part(scope), _RULES[_LSF].key) for scope in ("VA", "IL")},
                ),
                _BINS: Parts(
                    _order_said(_BINS_SCHEMA, _RULES[_BINS].key),
                    {
                        _UNSCOPED: _marked(
                            pa.table(
                                {_SCOPE: ["US"] * 3, "geo_id": pa.array([5, 6, 7], pa.int64()), "amount": [1, 2, 3]},
                                schema=_BINS_SCHEMA,
                            ),
                            _RULES[_BINS].key,
                        )
                    },
                ),
                _RACES: Parts(
                    _order_said(_RACES_SCHEMA, _RULES[_RACES].key),
                    {scope: _marked(rows, _RULES[_RACES].key) for scope, rows in by_scope.items()},
                ),
                # the locator value-keyed table's locator, as the copy's writer holds it beside the table
                # (``shared_copy._write_locator``): a part a scope, its locator values in value order and saying so
                f"{INDEX_PREFIXES[0]}{_RACES}": Parts(
                    _order_said(located.schema, _LOCATED_KEY),
                    {
                        scope: _marked(located.filter(pc.equal(located["part"], pa.scalar(scope))), _LOCATED_KEY)
                        for scope in ("IL", "VA")
                    },
                ),
            }
        )

    def publish(self, tables: Mapping[str, Any], base: str | None = None) -> str:
        self.made += 1
        name = f"c-{self.made}"
        self.store.publish(name, tables, base=base)
        return name

    def at(self, version: str | None = None) -> CopyAt:
        return CopyAt(root=str(self.store.root), version=version or self.version, rules=_RULES, schemas=_SCHEMAS)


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
def copy(store: SharedArrowStore, night_parts: dict[str, pa.Table]) -> _Copy:
    return _Copy(store, night_parts)


def _results_delta(rows: Sequence[tuple[str, int]], *, clears: Sequence[dict[str, str]] = ()) -> TableDelta:
    """a results commit whose write set only its key columns: its rows carry nothing else."""
    columns = (Column(name=_SCOPE, column_type=STRING_TYPE), Column(name="geo_id", column_type=BIGINT_TYPE))
    delta = TableDelta(name=_RESULTS, types=rail_arrow_types(columns), key=(_SCOPE, "geo_id"))
    if clears:
        delta.clears(clears)
    delta.arrow(
        pa.table({_SCOPE: [s for s, _ in rows], "geo_id": pa.array([g for _, g in rows], pa.int64())}),
        [_SCOPE, "geo_id"],
    )
    return delta


def _lsf_delta(rows: Sequence[tuple[str, int, str]]) -> TableDelta:
    columns = (
        Column(name=_SCOPE, column_type=STRING_TYPE),
        Column(name="run_id", column_type=BIGINT_TYPE),
        Column(name="item_key", column_type=STRING_TYPE),
    )
    delta = TableDelta(name=_LSF, types=rail_arrow_types(columns), key=(_SCOPE, "run_id", "item_key"))
    delta.arrow(
        pa.table(
            {
                _SCOPE: [s for s, _, _ in rows],
                "run_id": pa.array([r for _, r, _ in rows], pa.int64()),
                "item_key": [o for _, _, o in rows],
            }
        ),
        [_SCOPE, "run_id", "item_key"],
    )
    return delta


def _bins_delta(rows: Sequence[tuple[str, int]], *, clears: Sequence[dict[str, str]] = ()) -> TableDelta:
    columns = (
        Column(name=_SCOPE, column_type=STRING_TYPE),
        Column(name="geo_id", column_type=BIGINT_TYPE),
        Column(name="amount", column_type=BIGINT_TYPE),
    )
    delta = TableDelta(name=_BINS, types=rail_arrow_types(columns), key=(_SCOPE, "geo_id"))
    if clears:
        delta.clears(clears)
    delta.arrow(
        pa.table(
            {
                _SCOPE: [s for s, _ in rows],
                "geo_id": pa.array([g for _, g in rows], pa.int64()),
                "amount": pa.array([0] * len(rows), pa.int64()),
            }
        ),
        [_SCOPE, "geo_id", "amount"],
    )
    return delta


def _races_delta(rows: Sequence[tuple[str, str]], *, clears: Sequence[dict[str, str]] = ()) -> TableDelta:
    """a locator value-keyed commit (its key the locator value alone, its scope in the scope column); ``clears`` first, as a clear by locator value
    names no scope."""
    columns = (
        Column(name="item_key", column_type=STRING_TYPE),
        Column(name=_SCOPE, column_type=STRING_TYPE),
        Column(name="amount", column_type=BIGINT_TYPE),
    )
    delta = TableDelta(name=_RACES, types=rail_arrow_types(columns), key=("item_key",), scope_column=_SCOPE)
    if clears:
        delta.clears(clears)
    if not rows:
        return delta
    delta.arrow(
        pa.table(
            {
                "item_key": [o for o, _ in rows],
                _SCOPE: [s for _, s in rows],
                "amount": pa.array([0] * len(rows), pa.int64()),
            }
        ),
        ["item_key", "amount"],
    )
    return delta


class _Moves:
    """the cut's commits since its position, as the writer wrote them: an epoch log and delta files."""

    def __init__(self, root: Path, lists: ProcessWorkers) -> None:
        self.root = root
        self.lists = lists
        self.log = _Log()
        self.start = {table: self.log.add(table, rows=[ChangedRow(ids=["x"])]) for table in _SOURCES}
        self.written = 0

    def commit(self, table: str, delta: TableDelta) -> None:
        self.written += 1
        self.log.commit(table, _write(self.root, delta, f"v{self.written}"))

    async def keys(self, pool: SharedArrowPool) -> MovedKeys:
        # the writer's fold lists each commit in its table's durable list, as it does after each commit
        self.log.fold(self.root)
        head = self.log.head()
        return await moved_keys(
            pool,
            self.log,
            list(_SOURCES.values()),
            self.start,
            dict.fromkeys(_SOURCES, head),
            self.root,
            list_workers=self.lists,
            asks=_Asks(),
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


async def _rows(
    pool: SharedArrowPool, moved: MovedKeys, cut: str, copy: _Copy, version: str | None = None
) -> MovedRows:
    at = copy.at(version)
    with copy.store.lease(at.version):
        return await moved_rows(pool, moved, _spec(cut), at)


def _close(*held: MovedKeys | MovedRows) -> None:
    for each in held:
        if isinstance(each, MovedRows):
            each.close()
        elif each.segment is not None:
            each.segment.close()


def _bound(keys: int, rows: int, columns: int) -> int:
    """3tears' bound on one part's search (``arrow_keys.rows_at_keys``)."""
    return keys * (math.ceil(math.log2(rows + 1)) + 1) * columns


def _contract_schema(table: str) -> pa.Schema:
    """the file-set table's schema as the data contract declares it: its columns, as the copy types them."""
    columns, _key = _TABLES[table]
    return pa.schema([_SCHEMAS[table].field(column) for column in columns])


async def test_five_moved_keys_in_one_scope_take_five_rows_from_that_scopes_part_alone(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if the lookup is the table's or the scope's size and not the move's: 5 keys moved in VA (whose
    delta carried only the key columns) against 1,000,000 rows in 51 scope parts map VA's part alone, compare
    within the binary search's bound, take 5 rows and emit them whole, in the contract's schema."""
    va = _SCOPES.index("VA")
    geo = [va + len(_SCOPES) * n for n in (3, 70, 500, 9_000, 19_000)]
    moves.commit(_RESULTS, _results_delta([("VA", g) for g in geo]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[_RESULTS]
        assert table.verdict is RowsVerdict.DELTA and table.why is None
        counts = table.counts
        print(f"5 keys at night size: {counts}")  # noqa: T201
        assert counts.keys_asked == 5 and counts.taken == 5 and counts.parts_mapped == 1
        assert counts.compared <= _bound(5, night_parts["VA"].num_rows, 2)
        assert counts.upserts == 5 and counts.deletes == 0 and counts.emitted == 5 and not counts.located
        assert table.deletes is None and table.upserts is not None
        upserts = table.upserts.rows
        assert upserts.schema.equals(_contract_schema(_RESULTS))
        # whole: the copy's values, though the delta named the key columns alone
        assert upserts.column("geo_id").equals(pa.chunked_array([pa.array(geo, pa.int64())]))
        assert upserts.column("amount").equals(pa.chunked_array([pa.array([g * 3 for g in geo], pa.int64())]))
        assert pc.all(pc.equal(upserts["upload_timestamp"], "2026-11-03 23:00:00+00")).as_py()
        # no other table moved: none looked up, nothing read
        assert all(rows.tables[name].counts.keys_asked == 0 for name in (_LSF, _BINS, _RACES))
        assert rows.taken == 5 and rows.parts_mapped == 1 and rows.emitted == 5
    finally:
        _close(rows, moved)


async def test_a_moved_key_gone_from_the_copy_is_a_delete(pool: SharedArrowPool, copy: _Copy, moves: _Moves) -> None:
    """Flips if a key the copy no longer holds is dropped (a reader would keep a deleted row) or taken from the
    delta file's flag: the copy's word decides, its key columns alone in the deletes."""
    moves.commit(_RESULTS, _results([], deletes=[("VA", 7)]))
    moves.commit(_RESULTS, _results_delta([("VA", 50), ("VA", 1_000_000_007)]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[_RESULTS]
        assert table.counts.keys_asked == 3 and table.counts.upserts == 1 and table.counts.deletes == 2
        assert table.upserts is not None and table.deletes is not None
        # VA is the 51st scope: 50 is VA's (50 % 51), 7 is S07's, so gone from VA
        assert table.upserts.rows.column("geo_id").equals(pa.chunked_array([pa.array([50], pa.int64())]))
        deletes = table.deletes.rows
        assert deletes.schema.names == [_SCOPE, "geo_id"]
        assert sorted(zip(deletes[_SCOPE].to_pylist(), deletes["geo_id"].to_pylist(), strict=True)) == [
            ("VA", 7),
            ("VA", 1_000_000_007),
        ]
    finally:
        _close(rows, moved)


async def test_newest_rows_carry_located_from_the_copy(pool: SharedArrowPool, copy: _Copy, moves: _Moves) -> None:
    """Flips if an newest-rows row is emitted without its ``locator value`` (the copy's own column; no delta file carries it)."""
    moves.commit(_LSF, _lsf_delta([("VA", 2, "VA-S"), ("IL", 1, "IL-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[_LSF]
        assert table.counts.taken == 1 and table.counts.parts_mapped == 1
        assert table.upserts is not None
        upserts = table.upserts.rows
        assert upserts.schema.equals(_contract_schema(_LSF))
        assert upserts["located"].to_pylist() == ["located:VA-S"]
        # the copy's estimate, not the delta's
        assert upserts["estimate"].to_pylist() == [0.4]
    finally:
        _close(rows, moved)


async def test_unscoped_and_shared_keys_go_to_their_own_cuts_only(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a row held under ``US`` or a shared table's key reaches a scope's cut (a reader of one scope would get
    unscoped rows), or a scope's prefix clear reaches another scope's cut."""
    moves.commit(_RESULTS, _results_delta([("US", 3), ("VA", 50)], clears=[{_SCOPE: "IL"}]))
    moves.commit(_BINS, _bins_delta([("US", 6), ("VA", 99)]))
    moved = await moves.keys(pool)
    scope = await _rows(pool, moved, "VA", copy)
    unscoped = await _rows(pool, moved, _UNSCOPED, copy)
    shared = await _rows(pool, moved, _SHARED, copy)
    illinois = await _rows(pool, moved, "IL", copy)
    try:
        assert scope.tables[_RESULTS].counts.keys_asked == 1
        assert scope.tables[_BINS].counts.keys_asked == 0 and scope.tables[_BINS].upserts is None
        assert _said(scope.tables[_RESULTS].prefixes) == () and _said(scope.tables[_RESULTS].unsplit) == ()
        assert _said(illinois.tables[_RESULTS].prefixes) == ({_SCOPE: "IL"},)
        us = unscoped.tables[_RESULTS]
        assert us.counts.keys_asked == 1 and us.upserts is not None
        assert us.upserts.rows[_SCOPE].to_pylist() == ["US"] and us.upserts.rows["geo_id"].to_pylist() == [3]
        assert unscoped.tables[_BINS].counts.keys_asked == 0
        bins = shared.tables[_BINS]
        assert bins.counts.keys_asked == 2 and bins.counts.upserts == 1 and bins.counts.deletes == 1
        assert bins.upserts is not None and bins.upserts.rows["geo_id"].to_pylist() == [6]
        assert shared.tables[_RESULTS].counts.keys_asked == 0
    finally:
        _close(scope, unscoped, shared, illinois, moved)


async def test_each_cleared_prefix_goes_to_the_cuts_it_names_lent_where_the_moved_keys_wrote_it(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a cleared prefix reaches a cut it does not name or misses one it does, or reaches the writer other than
    lent from the moved keys' result: a prefix naming a scope goes to that scope's cut alone; one naming no scope (a
    clear by locator value, on a table keyed without its scope) to every scope's cut and the unscoped cut, where the copy cleared
    its rows whatever their scope, never the shared cut (no row of a table filed by scope is there); a shared table's to
    the shared cut alone; and no cut reads the copy for a clear."""
    moves.commit(_RESULTS, _results_delta([], clears=[{_SCOPE: "IL"}, {_SCOPE: "US"}]))
    moves.commit(_RACES, _races_delta([], clears=[{"item_key": "VA-G"}]))
    moves.commit(_BINS, _bins_delta([], clears=[{_SCOPE: "US"}]))
    moved = await moves.keys(pool)
    cuts = {cut: await _rows(pool, moved, cut, copy) for cut in ("VA", "IL", _UNSCOPED, _SHARED)}
    try:
        said = {
            cut: {
                name: (_said(table.prefixes), _said(table.unsplit))
                for name, table in rows.tables.items()
                if table.cleared
            }
            for cut, rows in cuts.items()
        }
        located = ((), ({"item_key": "VA-G"},))
        assert said == {
            "VA": {_RACES: located},
            "IL": {_RESULTS: (({_SCOPE: "IL"},), ()), _RACES: located},
            _UNSCOPED: {_RESULTS: (({_SCOPE: "US"},), ()), _RACES: located},
            _SHARED: {_BINS: (({_SCOPE: "US"},), ())},
        }
        for rows in cuts.values():
            assert rows.parts_mapped == 0, "a clear read the copy"
            for table in rows.tables.values():
                for cleared in table.cleared:
                    assert isinstance(cleared, SegmentRows) and cleared.segment is moved.segment
                    assert cleared.rows.num_rows == table.prefixes_cleared == 1
        racing = cuts["IL"].tables[_RACES].cleared[0]
        assert isinstance(racing, SegmentRows) and racing.rows.to_pylist() == [{"item_key": "VA-G"}]
    finally:
        _close(*cuts.values(), moved)


async def test_a_located_keyed_table_reads_through_its_locator_and_says_so(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a table keyed without its scope is not looked up through its locator, or its locator is read past
    3tears' bound (each locator part searched by value: keys x (ceil(log2(rows + 1)) + 1) summed over the locator's
    parts, counted in :attr:`TableCounts.located`), or a locator value the copy holds under another scope is upserted into
    this one: it is a delete here."""
    moves.commit(_RACES, _races_delta([("VA-G", "VA"), ("MOVED", "VA"), ("GONE", "VA")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy)
    try:
        table = rows.tables[_RACES]
        assert table.verdict is RowsVerdict.DELTA and table.why is None
        counts = table.counts
        print(f"locator table: {counts}")  # noqa: T201
        assert counts.keys_asked == 3
        # the locator: a part a scope (IL, VA), two locator values each
        assert 0 < counts.located <= sum(_bound(3, 2, 1) for _ in ("IL", "VA")) == 18
        # VA-G in VA's part, MOVED in Illinois'; GONE in no part
        assert counts.parts_mapped == 2 and counts.taken == 2
        # one key searched in each of the two parts mapped, two rows each
        assert counts.compared <= 2 * _bound(1, 2, 1)
        assert counts.upserts == 1 and counts.deletes == 2
        assert table.upserts is not None and table.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert table.deletes is not None
        assert sorted(table.deletes.rows["item_key"].to_pylist()) == ["GONE", "MOVED"]
        assert table.deletes.rows.schema.names == ["item_key"]
    finally:
        _close(rows, moved)


async def test_a_delete_marker_naming_no_scope_reaches_every_scope_cut_by_the_copys_word_and_not_the_unscoped(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a scope-less delete marker on a locator value-keyed table is looked up in the unscoped cut, or skipped by a
    scope's cut: each scope cut asks it through the locator and the copy's word decides (gone: a delete; held under
    this scope: an upsert; held under another: a delete here)."""
    columns = (Column(name="item_key", column_type=STRING_TYPE), Column(name=_SCOPE, column_type=STRING_TYPE))
    # a writer that does not record the scope on its markers: no scope column declared
    delta = TableDelta(name=_RACES, types=rail_arrow_types(columns), key=("item_key",))
    delta.arrow(pa.table({"item_key": ["VA-G"], _SCOPE: ["VA"]}), ["item_key", _SCOPE])
    delta.deletes([("GONE",), ("MOVED",)])
    moves.commit(_RACES, delta)
    moved = await moves.keys(pool)
    virginia = await _rows(pool, moved, "VA", copy)
    illinois = await _rows(pool, moved, "IL", copy)
    unscoped = await _rows(pool, moved, _UNSCOPED, copy)
    try:
        va = virginia.tables[_RACES]
        assert va.counts.keys_asked == 3
        assert va.upserts is not None and va.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert va.deletes is not None and sorted(va.deletes.rows["item_key"].to_pylist()) == ["GONE", "MOVED"]
        il = illinois.tables[_RACES]
        assert il.counts.keys_asked == 2
        assert il.upserts is not None and il.upserts.rows["item_key"].to_pylist() == ["MOVED"]
        assert il.deletes is not None and il.deletes.rows["item_key"].to_pylist() == ["GONE"]
        us = unscoped.tables[_RACES]
        assert us.counts.keys_asked == 0 and us.upserts is None and us.deletes is None
    finally:
        _close(virginia, illinois, unscoped, moved)


async def test_an_unknown_verdict_table_is_returned_untouched_as_one_that_cannot_advance(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a table whose moved keys are unknown (a reset in its range) is looked up as a delta, or makes another
    table one that cannot advance."""
    moves.log.add(_RESULTS, whole_table=True, reason=RESET_REASON)
    moves.commit(_LSF, _lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    assert moved.tables[_RESULTS].verdict is KeysVerdict.UNKNOWN
    rows = await _rows(pool, moved, "VA", copy)
    try:
        results = rows.tables[_RESULTS]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE and results.why == "reset"
        assert results.moved is moved.tables[_RESULTS]
        assert results.upserts is None and results.deletes is None and results.counts.keys_asked == 0
        assert rows.tables[_LSF].verdict is RowsVerdict.DELTA and rows.tables[_LSF].counts.taken == 1
    finally:
        _close(rows, moved)


async def test_a_part_not_marked_in_key_order_makes_its_table_one_that_cannot_advance(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a part whose writer did not say it is in key order is searched anyway, read another way, or makes
    another table one that cannot advance: the refusal is named."""
    unmarked = copy.publish(
        {_RESULTS: Parts(_RESULTS_SCHEMA, {"VA": night_parts["VA"].replace_schema_metadata(None)})}, base=copy.version
    )
    moves.commit(_RESULTS, _results_delta([("VA", 50)]))
    moves.commit(_LSF, _lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy, unmarked)
    try:
        results = rows.tables[_RESULTS]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE
        assert results.why is not None and "PartNotInKeyOrderError" in results.why
        assert results.upserts is None and results.deletes is None and results.counts.taken == 0
        assert rows.tables[_LSF].verdict is RowsVerdict.DELTA and rows.tables[_LSF].counts.taken == 1
    finally:
        _close(rows, moved)


async def test_a_table_not_in_its_rules_shape_cannot_advance_and_the_other_tables_are_still_read(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves, night_parts: dict[str, pa.Table]
) -> None:
    """Flips if a table the copy holds in another shape than its rule names (one whole part where the rule cuts it a
    part a scope: 3tears' ``MisshapenTableError``) fails the whole cut, breaks the worker pool, or is answered with its
    keys absent (deletes of rows the copy holds) or as a delta at all: it is that table's typed verdict, the refusal
    named, and the cut's other tables are read as ever, by the same pool."""
    whole = _marked(pa.concat_tables([night_parts["VA"], night_parts["S07"]]), _RULES[_RESULTS].key)
    misshapen = copy.publish(
        {_RESULTS: Parts(_order_said(_RESULTS_SCHEMA, _RULES[_RESULTS].key), {"all": whole})}, base=copy.version
    )
    moves.commit(_RESULTS, _results_delta([("VA", 50)]))
    moves.commit(_LSF, _lsf_delta([("VA", 1, "VA-G")]))
    moved = await moves.keys(pool)
    rows = await _rows(pool, moved, "VA", copy, misshapen)
    # the whole part dropped, the scope parts back
    recut = copy.publish(
        {_RESULTS: Parts(_order_said(_RESULTS_SCHEMA, _RULES[_RESULTS].key), {**night_parts, "all": None})},
        base=misshapen,
    )
    again = await _rows(pool, moved, "VA", copy, recut)
    try:
        results = rows.tables[_RESULTS]
        assert results.verdict is RowsVerdict.CANNOT_ADVANCE
        assert results.why is not None and results.why.startswith("MisshapenTableError: ")
        assert results.upserts is None and results.deletes is None, "never answered absent, never a delete"
        assert results.counts == TableCounts()
        lsf = rows.tables[_LSF]
        assert lsf.verdict is RowsVerdict.DELTA and lsf.counts.taken == 1 and lsf.upserts is not None
        # the pool is whole: the same cut read again over the copy re-cut to its rule's shape is a delta
        assert again.tables[_RESULTS].verdict is RowsVerdict.DELTA and again.tables[_RESULTS].counts.taken == 1
    finally:
        _close(rows, again, moved)


async def test_nothing_is_held_between_two_calls(pool: SharedArrowPool, copy: _Copy, moves: _Moves) -> None:
    """Flips if a call keeps anything for the next (rows, keys, a cache) or answers from it: the same keys asked twice
    cost the same and answer the same; a newer copy's rows are read afresh."""
    moves.commit(_RESULTS, _results_delta([("VA", 50), ("VA", 101)]))
    moved = await moves.keys(pool)
    first = await _rows(pool, moved, "VA", copy)
    second = await _rows(pool, moved, "VA", copy)
    newer = copy.publish(
        {
            _RESULTS: Parts(
                _order_said(_RESULTS_SCHEMA, _RULES[_RESULTS].key),
                {"VA": _marked(_results_part("VA", np.array([50])), _RULES[_RESULTS].key)},
            )
        },
        base=copy.version,
    )
    third = await _rows(pool, moved, "VA", copy, newer)
    try:
        one, two = first.tables[_RESULTS], second.tables[_RESULTS]
        assert one.counts == two.counts and one.counts.taken == 2
        assert one.upserts is not None and two.upserts is not None
        assert one.upserts.rows.equals(two.upserts.rows)
        assert len(first.segments) == len(second.segments) == 1
        assert first.segments[0].name != second.segments[0].name
        three = third.tables[_RESULTS]
        assert three.counts.upserts == 1 and three.counts.deletes == 1
        assert three.deletes is not None and three.deletes.rows["geo_id"].to_pylist() == [101]
    finally:
        _close(first, second, third, moved)


async def test_a_cuts_tables_are_read_in_one_job_their_keys_lent_and_nothing_handed(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if a cut's moved tables are read one job a table (and a trimmed table a second job), or their keys are
    handed (copied by the serving process) rather than lent from the moved keys' result: three tables moved in
    VA, the locator value-keyed one trimmed, are one job and 0 bytes handed, each table's answer as before."""
    moves.commit(_RESULTS, _results_delta([("VA", 50), ("VA", 101)]))
    moves.commit(_LSF, _lsf_delta([("VA", 2, "VA-S")]))
    moves.commit(_RACES, _races_delta([("VA-G", "VA"), ("MOVED", "VA")]))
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
        assert rows.tables[_RESULTS].counts.upserts == 2 and rows.tables[_LSF].counts.upserts == 1
        located = rows.tables[_RACES]
        assert located.upserts is not None and located.upserts.rows["item_key"].to_pylist() == ["VA-G"]
        assert located.deletes is not None and located.deletes.rows["item_key"].to_pylist() == ["MOVED"]
        assert {segment for table in rows.tables.values() for segment in _segments_of(table)} == set(rows.segments)
        # what one job a table handed: each table's cut keys, the copy's key columns, copied by the serving process
        handed = 0
        for name in (_RESULTS, _LSF, _RACES):
            keys = moved.tables[name].of_cut("VA")
            assert keys is not None
            handed += keys.select(list(_RULES[name].key)).nbytes
        print(f"one job, 0 bytes handed; one job a table handed {handed} bytes in 4 jobs")  # noqa: T201
    finally:
        _close(rows, moved)


def _segments_of(table: Any) -> list[Any]:
    return [each.segment for each in (table.upserts, table.deletes) if each is not None]


async def test_the_moved_keys_result_is_lent_never_closed_and_one_closed_too_soon_is_refused(
    pool: SharedArrowPool, copy: _Copy, moves: _Moves
) -> None:
    """Flips if the stage closes the moved keys' result it was lent (its caller closes it, after the writer has the
    rows), keeps its own result open past :meth:`MovedRows.close`, or reads with a lender already closed: the lender is
    still open and lendable after the stage returns and after its rows are closed; the stage's one result is closed by
    its close; and a moved keys' result closed before the stage is refused before any job runs."""
    moves.commit(_RESULTS, _results_delta([("VA", 50)]))
    moved = await moves.keys(pool)
    assert moved.segment is not None
    names = moved.tables[_RESULTS].names_of_cut("VA")
    rows = await _rows(pool, moved, "VA", copy)
    try:
        (own,) = rows.segments
        assert moved.segment.lend(names).tables == names, "the stage closed the result it was lent"
        rows.close()
        with pytest.raises(ValueError, match="is closed"):
            own.lend(own.tables)
        assert moved.segment.lend(names).tables == names, "closing the rows closed the lender"
        assert moved.tables[_RESULTS].rows is not None and moved.tables[_RESULTS].rows.num_rows == 1
    finally:
        _close(rows, moved)
    measured = MeasuringPool(pool)
    at = copy.at()
    with copy.store.lease(at.version), pytest.raises(ValueError, match="is closed"):
        await moved_rows(measured, moved, _spec("VA"), at)
    assert measured.jobs == (), "a job ran with its lender closed"
