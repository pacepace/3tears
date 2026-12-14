"""One walk a pass (``moved_keys.RangeWalks``): every set of a pass reading the same range shares one walk of its delta
files, and a walk holds the range's distinct keys, never its rows.

The contract: a pass of 13 sets over one range reads the range's files and key rows once, not once a set (the work is
the rows that changed, never rows x sets); each set's moved keys are exactly what its own walk answers (the same
tables, schemas and cuts, filed by its own source); a walk folds as it goes and answers exactly what one group-by of
every row answers; and the walk's job allocates at most a bound set by its distinct keys and its fold, whatever the
range's length.

WHY (reports, dev history reload 2026-12-14, ``diagnosis-dev-history-reload-2026-12-14.md`` items 2 and 4): each of
13 report sets walked the same range for itself, one pass read 0.72 to 1.06 billion key rows to write 6.2 to 8.6
million and took about 32 minutes, and the walk's job grew 1.0 to 3.5 GiB against its worker's 2 GiB.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Final

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
import pytest
from threetears.core.collections.delta_files import read_delta_key_rows
from threetears.core.collections.epoch_change import RESET_REASON, ChangedRow
from threetears.core.collections.moved_keys import (
    CUT_COLUMN,
    DELETED_COLUMN,
    CutRule,
    MovedKeys,
    MovedSource,
    RangeWalks,
    TableRead,
    moved_keys,
    plan_reads,
    read_moved_keys,
)
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

from packages.core.tests.unit.collections.moved_keys_world import (
    CUT_RULE,
    RESULTS_TABLE,
    SCOPE_COLUMN,
    SCOPES,
    MovedLog,
    NamedAsks,
    results_commit,
    written_file,
)

#: a pass's report sets, as the reports product's browser files run them (13 on dev, 2026-12-14)
_SETS: Final = 13
#: the versions one pass covers (8 on the writer, 2026-12-14: ``covered 8``)
_VERSIONS: Final = 8
#: the rows each version rewrites, across every scope: a history reload rewrites the same keys again each version
_ROWS: Final = 20_000

_RESULTS: Final = MovedSource(
    table=RESULTS_TABLE, key=(SCOPE_COLUMN, "geo_id"), scope_column=SCOPE_COLUMN, cuts=CUT_RULE
)


def _sources(at: int) -> MovedSource:
    """the set ``at``'s source: the same table, filed by its own rule (most by scope; one by every cut, one shared, one
    with another unscoped cut), so the sets share a walk and file its keys each their own way."""
    if at == 10:
        return replace(_RESULTS, every_cut=True)
    if at == 11:
        return replace(_RESULTS, shared=True)
    if at == 12:
        return replace(_RESULTS, cuts=CutRule(unscoped="S02", shared="all"))
    return _RESULTS


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker process over a shared store of its own."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=2 << 30)
    made = SharedArrowPool(
        store,
        workers=1,
        private_bytes=1 << 30,
        name="one-walk-test",
        preload=("threetears.core.collections.moved_keys",),
    )
    yield made
    await made.close()


@pytest.fixture
async def lists() -> AsyncIterator[ProcessWorkers]:
    """the process workers the durable lists' blocks are read in."""
    made = ProcessWorkers(workers=1, name="one-walk-lists")
    yield made
    await made.close()


def _history(root: Path, versions: int, rows: int) -> tuple[MovedLog, str, int]:
    """a history reload's range: ``versions`` commits each rewriting ``rows`` keys across every scope, one deleting a
    few keys and one clearing a scope; the log, the token the sets stand at, and the key rows the range's files hold."""
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    held = 0
    for version in range(versions):
        written = [(SCOPES[n % len(SCOPES)], n) for n in range(rows)]
        deletes = [(SCOPES[n % len(SCOPES)], n) for n in range(rows, rows + 7)] if version == 2 else []
        clears = [{SCOPE_COLUMN: "S01"}] if version == versions // 2 else []
        delta = results_commit(written, deletes=deletes, clears=clears)
        log.commit(RESULTS_TABLE, written_file(root, delta, f"v{version}-history"))
        held += rows + len(deletes)
    log.fold(root)
    return log, start, held


async def _read(
    pool: SharedArrowPool,
    lists: ProcessWorkers,
    log: MovedLog,
    root: Path,
    source: MovedSource,
    start: str,
    walks: RangeWalks | None,
    *,
    whole_on_reset: bool = False,
) -> MovedKeys:
    return await moved_keys(
        pool,
        log,
        [source],
        {source.table: start},
        {source.table: log.head()},
        root,
        list_workers=lists,
        asks=NamedAsks(),
        walks=walks,
        whole_on_reset=whole_on_reset,
    )


def _same(shared: MovedKeys, alone: MovedKeys) -> None:
    """a set's moved keys from the pass's shared walk are exactly its own walk's: every table, schema and cut."""
    one, other = shared.tables[RESULTS_TABLE], alone.tables[RESULTS_TABLE]
    assert one.rows is not None and other.rows is not None
    assert one.rows.equals(other.rows, check_metadata=True), "the moved keys, their schema and order"
    assert one.rows.schema.equals(other.rows.schema, check_metadata=True)
    for name in ("cut_counts", "prefixes", "clears"):
        mine, theirs = getattr(one, name), getattr(other, name)
        assert (mine is None) == (theirs is None), name
        assert mine is None or mine.equals(theirs, check_metadata=True), name
    assert (one.prefix_cuts is None) == (other.prefix_cuts is None)
    assert one.prefix_cuts is None or one.prefix_cuts.equals(other.prefix_cuts)
    assert one.cut_names == other.cut_names
    assert (one.verdict, one.reached, one.reached_at, one.stopped_by) == (
        other.verdict,
        other.reached,
        other.reached_at,
        other.stopped_by,
    )
    assert (one.clears_named, one.clears_unplaced, one.list_blocks_read) == (
        other.clears_named,
        other.clears_unplaced,
        other.list_blocks_read,
    )
    for cut in ("S00", "S01", "US", "S02", "shared", "all"):
        mine_of, theirs_of = one.of_cut(cut), other.of_cut(cut)
        assert mine_of is not None and theirs_of is not None and mine_of.equals(theirs_of), cut


def _close(*moved: MovedKeys) -> None:
    """each read's result closed, but one the pass's walks kept (closed with them)."""
    for each in moved:
        if each.segment is not None and not each.kept:
            each.segment.close()


async def test_thirteen_sets_over_one_range_read_its_files_once_and_each_gets_its_own_keys(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a pass of 13 sets over one range reads the range's delta files or key rows more than once (reads that
    grow with the number of sets: 13 x the rows changed on the old code, 2,080,091 key rows for 160,007 changed), or a
    set's keys from the shared walk differ in any table, schema, row or cut from its own walk's. Every set files the
    keys by its own source (scope, every cut, shared, another unscoped cut)."""
    root = tmp_path / "delta"
    log, start, changed = await asyncio.to_thread(_history, root, _VERSIONS, _ROWS)
    shared: list[MovedKeys] = []
    alone: list[MovedKeys] = []
    try:
        async with RangeWalks() as walks:
            for at in range(_SETS):
                shared.append(await _read(pool, lists, log, root, _sources(at), start, walks))
            assert (walks.walked, walks.shared) == (1, _SETS - 1), "one walk, every other set lent its keys"
            assert [moved.kept for moved in shared] == [True] + [False] * (_SETS - 1), "the walk's result is the pass's"
            files = sum(moved.files_read for moved in shared)
            rows = sum(moved.key_rows_read for moved in shared)
            print(f"13 sets sharing a pass's walk: {files} files, {rows} key rows read for {changed} changed")  # noqa: T201
            assert files == _VERSIONS, f"the range's files once a pass, not once a set: {files}"
            assert rows == changed, f"the range's key rows once a pass ({changed} changed), not once a set: {rows}"
        for at in range(_SETS):
            alone.append(await _read(pool, lists, log, root, _sources(at), start, None))
        print(  # noqa: T201
            f"13 sets each walking alone: {sum(m.files_read for m in alone)} files, "
            f"{sum(m.key_rows_read for m in alone)} key rows read"
        )
        for mine, own in zip(shared, alone, strict=True):
            _same(mine, own)
    finally:
        _close(*shared, *alone)


async def test_a_closed_pass_answers_no_read(pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path) -> None:
    """Flips if a read is answered from a pass's walks after the pass closed them (their keys are let go)."""
    root = tmp_path / "delta"
    log, start, _changed = await asyncio.to_thread(_history, root, 2, 50)
    walks = RangeWalks()
    await walks.aclose()
    with pytest.raises(ValueError, match="closed"):
        await _read(pool, lists, log, root, _RESULTS, start, walks)
    await walks.aclose()


async def test_a_set_standing_elsewhere_walks_its_own_range(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a set whose range differs (it stands at another position) is answered from another range's walk: its
    keys are then another range's."""
    root = tmp_path / "delta"
    log, start, _changed = await asyncio.to_thread(_history, root, 3, 40)
    later = log.at(f"{log.head().rpartition(':')[0]}:{int(log.head().rpartition(':')[2]) - 1}")
    try:
        async with RangeWalks() as walks:
            first = await _read(pool, lists, log, root, _RESULTS, start, walks)
            other = await _read(pool, lists, log, root, _RESULTS, later, walks)
            assert (walks.walked, walks.shared) == (2, 0)
            assert other.files_read == 1 and first.files_read == 3
        alone = await _read(pool, lists, log, root, _RESULTS, later, None)
        _same(other, alone)
    finally:
        _close(first, other, alone)


def _with_reset(root: Path) -> tuple[MovedLog, str]:
    """a range holding a reset of the results (the empty prefix, then two rows written back) between keyed commits,
    folded into the list, whose entry then says reset; the log and the token the sets stand at."""
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    for at in range(3):
        log.commit(RESULTS_TABLE, written_file(root, results_commit([("S00", 100 + at)]), f"v{at}-before"))
    reset = results_commit([("S00", 1), ("S01", 2)])
    reset.prefixes = ({},)
    log.add(RESULTS_TABLE, whole_table=True, reason=RESET_REASON, delta_file=written_file(root, reset, "v-reset"))
    for at in range(3):
        log.commit(RESULTS_TABLE, written_file(root, results_commit([("S01", 200 + at)]), f"v{at}-after"))
    log.fold(root)
    return log, start


async def test_a_walk_left_without_its_keys_for_a_reset_is_never_lent_to_a_read_that_needs_them(
    pool: SharedArrowPool, lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if a pass's read that needs a reset table's keys (``whole_on_reset`` False: a cut writing the reset as a
    delta) is lent a walk another read left without them (``whole_on_reset`` True), and so answers no key for a range
    that moved keys: wrong, not late. Also flips if a walk left without its keys is lent to a read of another source
    (whether the clear is whole is the source's filing), or if reads asking the same of the same source stop sharing
    one walk. Each read answers what its own walk alone answers."""
    root = tmp_path / "delta"
    log, start = await asyncio.to_thread(_with_reset, root)
    other_source = replace(_RESULTS, shared=True)
    made: list[MovedKeys] = []
    alone: list[MovedKeys] = []
    try:
        async with RangeWalks() as walks:
            unread = await _read(pool, lists, log, root, _RESULTS, start, walks, whole_on_reset=True)
            keyed = await _read(pool, lists, log, root, _RESULTS, start, walks)
            made += [unread, keyed]
            assert (walks.walked, walks.shared) == (2, 0), "a read needing the keys walks its own"
            again_unread = await _read(pool, lists, log, root, _RESULTS, start, walks, whole_on_reset=True)
            again_keyed = await _read(pool, lists, log, root, _RESULTS, start, walks)
            elsewhere = await _read(pool, lists, log, root, other_source, start, walks, whole_on_reset=True)
            made += [again_unread, again_keyed, elsewhere]
            assert (walks.walked, walks.shared) == (3, 2), "the same ask of the same source shares; another walks"
        first, second = unread.tables[RESULTS_TABLE], again_unread.tables[RESULTS_TABLE]
        assert first.keys_unread and second.keys_unread and first.rows is None and second.rows is None
        assert first.key_rows_read == 0 and first.files_read == 7
        assert elsewhere.tables[RESULTS_TABLE].keys_unread
        for read in (keyed, again_keyed):
            table = read.tables[RESULTS_TABLE]
            assert not table.keys_unread and table.rows is not None and table.rows.num_rows == 8, "every key moved"
        alone.append(await _read(pool, lists, log, root, _RESULTS, start, None))
        _same(again_keyed, alone[0])
        _same(keyed, alone[0])
    finally:
        _close(*made, *alone)


# -- the walk folds as it goes ---------------------------------------------------------------------------------------


async def _reads(lists: ProcessWorkers, log: MovedLog, root: Path, source: MovedSource, start: str) -> list[TableRead]:
    planned, _costs = await plan_reads(
        log, [source], {source.table: start}, {source.table: log.head()}, root, workers=lists
    )
    return [read for read in planned.values() if isinstance(read, TableRead)]


def _all_at_once(root: Path, read: TableRead) -> pa.Table:
    """the moved keys as the walk answered them before it folded, written out here as the spec: every file's key rows
    read and held, one group-by of them all (one row a key, its last delete flag), each filed under its scope's cut
    (the unscoped cut for none or its own value), sorted by cut then key."""
    pieces = []
    for record in read.span.records:
        assert record.file is not None
        found = read_delta_key_rows(root / record.file, state_column=read.source.scope_column, table=read.source.table)
        pieces.append(found.rows)
    rows = pa.concat_tables(pieces, promote_options="default")
    key = list(read.source.key)
    last = pa.TableGroupBy(rows, key, use_threads=False).aggregate([(DELETED_COLUMN, "last")])
    last = last.rename_columns([*key, DELETED_COLUMN]).select([*key, DELETED_COLUMN])
    scope = pc.cast(last[SCOPE_COLUMN], pa.string())
    unscoped = pc.or_kleene(pc.is_null(scope), pc.equal(scope, CUT_RULE.unscoped))
    cut = pc.if_else(unscoped, pa.scalar(CUT_RULE.unscoped, pa.string()), scope)
    filed = last.append_column(pa.field(CUT_COLUMN, pa.string(), nullable=False), cut)
    return filed.sort_by([(CUT_COLUMN, "ascending"), *((column, "ascending") for column in key)])


@pytest.mark.parametrize("fold_rows", [1, 7, 64, 1 << 20])
async def test_a_walk_folding_as_it_goes_answers_what_one_group_by_of_every_row_does(
    lists: ProcessWorkers, tmp_path: Path, fold_rows: int
) -> None:
    """Flips if folding the keys as the walk goes changes any key, its last delete flag, its cut, its order or its
    schema from one group-by of every row of the range; or if the walk holds more than about twice its distinct keys
    and one fold's rows (it held every row of the range before)."""
    root = tmp_path / "delta"
    log = MovedLog()
    start = log.add(RESULTS_TABLE, rows=[ChangedRow(ids=["x"])])
    distinct: set[tuple[str, int]] = set()
    biggest = 0
    for version in range(12):
        written = [(SCOPES[(n + version) % 5], n) for n in range(version * 3, version * 3 + 40)]
        deletes = [(SCOPES[n % 5], n) for n in range(version, version + 4)]
        log.commit(RESULTS_TABLE, written_file(root, results_commit(written, deletes=deletes), f"v{version}-fold"))
        distinct |= set(written) | set(deletes)
        biggest = max(biggest, len(written) + len(deletes))
    log.fold(root)
    (read,) = await _reads(lists, log, root, _RESULTS, start)
    ((rows, walk, _clears),) = read_moved_keys(str(root), [read], fold_rows=fold_rows)
    expected = _all_at_once(root, read)
    assert rows is not None and rows.equals(expected, check_metadata=True)
    assert rows.schema.equals(expected.schema, check_metadata=True)
    assert walk.key_rows_read == 12 * 44
    bound = 2 * len(distinct) + biggest + fold_rows
    assert walk.key_rows_held <= bound, f"held {walk.key_rows_held} rows at once, bound {bound}"


# -- the walk's memory at night size -----------------------------------------------------------------------------------

#: the versions and rows the night-size memory range holds: a history reload of 24 versions, each rewriting the same
#: 100,000 keys (2.4 million key rows read, 100,000 distinct)
_NIGHT_VERSIONS: Final = 24
_NIGHT_ROWS: Final = 100_000
#: the fold the night-size walk is held to: the module's own is a million rows, about half this range
_NIGHT_FOLD: Final = 200_000


async def test_the_walks_memory_is_its_distinct_keys_and_one_fold_never_its_range(
    lists: ProcessWorkers, tmp_path: Path
) -> None:
    """Flips if the walk holds more key rows at once than about twice its distinct keys and one fold
    (:attr:`TableWalk.key_rows_held`), whatever the range's length, at night size: a history reload's range of 2.4
    million key rows over 100,000 keys, folded every :data:`_NIGHT_FOLD` rows. Before, the walk held every file's read
    to its end: the range's 2.4 million rows, and every file of it mapped whole.

    WHY rows held and not bytes: a file's read is zero-copy from its mapping, which neither Arrow's allocation count
    nor macOS's footprint sees (the walk that held every file and this one both counted about 6 MB allocated in a
    worker on macOS, 2026-12-13); Linux's resident high water sees it, and that is what grew on dev. The walk copies
    each file's keys out as it takes it and lets the file go, so it maps one file at a time beside the rows counted
    here. Walked here, on a thread, so the fold's size is the test's."""
    root = tmp_path / "delta"
    log, start, changed = await asyncio.to_thread(_history, root, _NIGHT_VERSIONS, _NIGHT_ROWS)
    (read,) = await _reads(lists, log, root, _RESULTS, start)
    held_bound = 2 * _NIGHT_ROWS + _NIGHT_FOLD + _NIGHT_ROWS + 7
    ((_rows, walk, _clears),) = await asyncio.to_thread(
        partial(read_moved_keys, str(root), [read], fold_rows=_NIGHT_FOLD)
    )
    print(f"walk of {changed} key rows over {_NIGHT_ROWS} keys: held at most {walk.key_rows_held} (bound {held_bound})")  # noqa: T201
    assert walk.key_rows_read == changed
    assert walk.key_rows_held <= held_bound < changed // 4, f"held {walk.key_rows_held} key rows at once"
