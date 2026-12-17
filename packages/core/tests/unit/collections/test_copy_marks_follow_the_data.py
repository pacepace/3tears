"""a copy's marks, as handed to consumers, follow the data it holds, never the log's head (owner's ruling 2026-12-15).

Evidence (cobalt dev, 2026-12-15, reports' ``diagnosis-rebuilt-cuts-token-drift-2026-12-15``): two replicas at
identical data held different tokens for the same tables (951388 against 951416), moved with no commit: each copy's
quiet pass took its walk's mark to the log's head as it read it, and the copy's marks were the walk's. Consumers compare
marks by token (``cut_claims.reaches``, reports' files check), so identical data read as different until the next
commit. The contract this pins:

- two copies fed the same records, their walks caught up to different log heads (other tables' records between),
  hold equal marks for every table, by ``marks()`` and by a pin's (``current()``);
- a cut listed at one copy's marks reaches the other's, both ways;
- a real record of the table moves that copy's mark, and the copy behind is seen as not reached;
- a checkpoint still records the walk's marks, from which a restart walks the log;
- at night size, a five-row change reads five rows from L3, and the quiet moves read none;
- quiet-time cleanup's own record is never a copy's mark (run 27): copies started either side of one, and a copy that
  walked one, hold the table's newest data record, read by the same keyed reads.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Sequence
from typing import Any

import numpy as np
import pytest

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")

from packages.core.tests.copy_workers_support import COPY_WORKERS  # noqa: E402
from threetears.core.cache.duckdb_binds import run_bound  # noqa: E402
from threetears.core.collections import CollectionRegistry  # noqa: E402
from threetears.core.collections.copy_checkpoint import Checkpoint, CopyCheckpoints  # noqa: E402
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable  # noqa: E402
from threetears.core.collections.cut_claims import Recorded, reaches  # noqa: E402
from threetears.core.collections.epoch_change import ChangedRow, EpochChange, EpochQuiet, EpochWalk  # noqa: E402
from threetears.core.collections.shared_copy import ROWS, ChangePage  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column  # noqa: E402
from threetears.core.testing.kv import FakeNatsClient  # noqa: E402
from threetears.core.testing.published_copy import SharedCopy  # noqa: E402
from threetears.epoch import EpochGenerationReader, EpochGenerationSource  # noqa: E402

_TABLE = "votes"
_KEY = ("state", "geo_id")
_COLUMNS = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
)
#: the night (``threetears.core.testing.change_costs``): a million rows over 51 scopes
_NIGHT_ROWS = 1_000_000
_NIGHT_SCOPES = 51


def _count(token: str) -> int:
    return int(token.rpartition(":")[2])


class _L3:
    """L3 as a DuckDB answering the follower's statements; counts the rows each read returned."""

    async def answers_from_yugabyte(self) -> bool:
        return False

    def __init__(self) -> None:
        self.db = duckdb.connect(":memory:")
        self.db.execute(
            f"CREATE TABLE {_TABLE} (state VARCHAR, geo_id BIGINT, votes BIGINT, PRIMARY KEY (state, geo_id))"
        )
        self.rows_read = 0
        self.statements = 0

    def put(self, rows: Any) -> None:
        """put an Arrow table of rows, one statement."""
        self.db.register("_put", rows)
        try:
            self.db.execute(f"INSERT OR REPLACE INTO {_TABLE} (state, geo_id, votes) SELECT * FROM _put")  # noqa: S608
        finally:
            self.db.unregister("_put")

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        def run() -> list[dict[str, Any]]:
            def as_dicts(result: Any) -> list[dict[str, Any]]:
                names = [d[0] for d in result.description]
                return [dict(zip(names, row, strict=True)) for row in result.fetchall()]

            return run_bound(self.db.cursor(), sql, params, as_dicts)

        rows = await asyncio.to_thread(run)
        if sql.startswith("SELECT version()"):
            return rows
        self.statements += 1
        self.rows_read += len(rows)
        return rows


class _QuietLog:
    """the epoch log of one followed table among others: one sequence every table's records take, so other tables'
    records move the log's head past the table's newest; it vouches a quiet stretch as the epoch bucket does
    (``EpochLogExtent.quiet_after``: the head, when the log holds nothing of the table after the mark)."""

    def __init__(self) -> None:
        self.head = 0
        self.newest = 0
        self.records: dict[str, EpochChange] = {}

    async def current(self, table: str) -> str:
        return f"inc:{self.newest}"

    def commit(self, keys: Sequence[tuple[str, int]]) -> str:
        self.head += 1
        self.newest = self.head
        token = f"inc:{self.head}"
        self.records[token] = EpochChange(
            table=_TABLE, token=token, whole_table=False, rows=[ChangedRow(ids=[s, str(g)]) for s, g in keys]
        )
        return token

    def warmed(self) -> str:
        """a record of the table no copy walks: the one its warm reads past."""
        self.head += 1
        self.newest = self.head
        return f"inc:{self.head}"

    def others(self, records: int) -> None:
        """other tables' records: the head moves, the table's newest does not."""
        self.head += records

    async def change(self, table_name: str, token: str) -> EpochChange | None:
        return self.records.get(token)

    async def changes_after(self, table_name: str, after: str, upto: str) -> EpochWalk:
        low, high = _count(after), _count(upto)
        held = sorted(
            (record for token, record in self.records.items() if low < _count(token) <= high),
            key=lambda record: _count(record.token),
        )
        return EpochWalk(changes=tuple(held), complete=True)

    async def continues(self, incarnation: str) -> None:
        return None

    async def quiet_after(self, table_name: str, mark: str) -> EpochQuiet:
        at = _count(mark)
        quiet = self.newest <= at < self.head
        return EpochQuiet(through=f"inc:{self.head}" if quiet else None)


class _Seqlock:
    """the writer's stamp: a version that moves with every write of any scope, as reports' does."""

    def __init__(self) -> None:
        self.version = 0

    async def settled(self) -> Any:
        return self.version


class _Store:
    """an Object Store in memory."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, name: str, data: bytes) -> None:
        self.objects[name] = data

    async def get(self, name: str) -> bytes:
        return self.objects[name]

    async def require_room(self, objects: Sequence[tuple[str, int]]) -> int:
        return sum(size for _, size in objects)

    async def list_names(self, *, prefix: str = "") -> list[str]:
        return [n for n in self.objects if n.startswith(prefix)]

    async def retire(self, names: list[str]) -> None:
        for name in names:
            self.objects.pop(name, None)


class _Pointers:
    """a pointer bucket in memory: create-if-absent and compare-and-set by revision."""

    def __init__(self) -> None:
        self.entries: dict[str, tuple[bytes, int]] = {}
        self.revision = 0

    async def get_entry(self, *, key: str) -> tuple[bytes, int] | None:
        return self.entries.get(key)

    async def create(self, *, key: str, value: bytes, ttl: Any = None) -> int | None:
        if key in self.entries:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def update(self, *, key: str, value: bytes, revision: int, ttl: Any = None) -> int | None:
        held = self.entries.get(key)
        if held is None or held[1] != revision:
            return None
        self.revision += 1
        self.entries[key] = (value, self.revision)
        return self.revision

    async def delete(self, *, key: str, revision: int | None = None, marker_ttl: Any = None) -> bool:
        return self.entries.pop(key, None) is not None

    async def list_keys(self, *, prefix: str = "") -> list[str]:
        return [k for k in self.entries if k.startswith(prefix)]


_TABLES = [FollowedTable(name=_TABLE, key=_KEY, columns=_COLUMNS)]


def _copy(
    l3: _L3,
    log: _QuietLog | EpochGenerationReader,
    lock: _Seqlock,
    *,
    store: _Store | None = None,
    pointers: _Pointers | None = None,
    shared: SharedCopy | None = None,
    registry: CollectionRegistry | None = None,
) -> tuple[CopyFollower, CopyCheckpoints | None]:
    """one replica's copy of the table over the shared L3 and log, with its checkpoints when given a store; over
    ``shared`` when given (a copy already holding rows)."""
    shared = SharedCopy(_TABLES) if shared is None else shared
    registry = CollectionRegistry() if registry is None else registry
    checkpoints = (
        None
        if store is None or pointers is None
        else CopyCheckpoints(
            name="votes",
            tables=_TABLES,
            backend=shared.copy,
            store=store,
            pointers=pointers,
            retire=store.retire,
            owner="a",
        )
    )
    registry.follow_generation(_TABLE)
    follower = CopyFollower(
        registry,
        _TABLES,
        shared.copy,
        l3,
        settled=lock.settled,
        generation=log.read if isinstance(log, EpochGenerationReader) else log.current,
        changes=log,
        page_size=50,
        checkpoints=checkpoints,
        drift_workers=COPY_WORKERS,
        queries=shared.queries,
    )
    follower.register()
    return follower, checkpoints


def _rows(states: int, per_state: int, votes: int = 1) -> Any:
    """``states * per_state`` rows, row ``n`` of the ``n % states``-th state, built as Arrow (no object a row)."""
    count = states * per_state
    names = pa.array([f"S{n:02d}" for n in range(states)], pa.string())
    indices = pa.array(np.arange(count, dtype=np.int32) % states)
    return pa.table(
        {
            "state": pa.DictionaryArray.from_arrays(indices, names).cast(pa.string()),
            "geo_id": pa.array(np.arange(count, dtype=np.int64)),
            "votes": pa.array(np.full(count, votes, dtype=np.int64)),
        }
    )


@pytest.fixture
def l3() -> Iterator[_L3]:
    held = _L3()
    yield held
    held.db.close()


async def _warm(follower: CopyFollower) -> None:
    await follower.warm()
    assert await follower.catch_up()


async def _pass(follower: CopyFollower, lock: _Seqlock) -> None:
    """a pass after a write of some other scope: the stamp moves, so the copy is labelled anew."""
    lock.version += 1
    assert await follower.catch_up()


async def _pinned(follower: CopyFollower) -> dict[str, str | None]:
    async with follower.current() as (_, stamp, marks):
        assert stamp is not None
        return dict(marks)


def _listed(marks: dict[str, str | None]) -> Recorded:
    """a cut listed at a copy's marks."""
    return Recorded(reached={table: token for table, token in marks.items() if token is not None})


def _wanted(marks: dict[str, str | None]) -> dict[str, str]:
    return {table: token for table, token in marks.items() if token is not None}


async def test_two_copies_caught_up_to_different_heads_hold_equal_marks_and_reach_each_other(l3: _L3) -> None:
    log, lock = _QuietLog(), _Seqlock()
    l3.put(_rows(4, 50))
    log.warmed()
    ones, twos = CollectionRegistry(), CollectionRegistry()
    (first, _), (second, _) = _copy(l3, log, lock, registry=ones), _copy(l3, log, lock, registry=twos)
    await _warm(first)
    await _warm(second)
    l3.put(pa.table({"state": ["S01"], "geo_id": [1], "votes": [9]}))
    data = log.commit([("S01", 1)])
    await _pass(first, lock)
    await _pass(second, lock)

    log.others(1)
    await _pass(first, lock)
    log.others(3)
    await _pass(second, lock)
    walked = (ones.generation_marks.recorded(_TABLE), twos.generation_marks.recorded(_TABLE))
    assert walked[0] != walked[1], "each walk stands at the head its pass read: the copies differ only there"

    assert first.marks() == second.marks() == {_TABLE: data}
    pinned = await _pinned(first), await _pinned(second)
    assert pinned[0] == pinned[1] == {_TABLE: data}, "a pin's marks are at the data the change holds"
    assert reaches(_listed(pinned[0]), _wanted(pinned[1])) and reaches(_listed(pinned[1]), _wanted(pinned[0]))


async def test_a_new_record_moves_the_copy_that_applied_it_and_the_copy_behind_is_not_reached(l3: _L3) -> None:
    log, lock = _QuietLog(), _Seqlock()
    l3.put(_rows(4, 50))
    log.warmed()
    (first, _), (second, _) = _copy(l3, log, lock), _copy(l3, log, lock)
    await _warm(first)
    await _warm(second)
    log.others(2)
    await _pass(first, lock)
    log.others(5)
    await _pass(second, lock)
    before = await _pinned(second)

    l3.put(pa.table({"state": ["S02"], "geo_id": [2], "votes": [7]}))
    written = log.commit([("S02", 2)])
    await _pass(first, lock)
    ahead = await _pinned(first)
    assert ahead == {_TABLE: written} != before
    assert not reaches(_listed(before), _wanted(ahead)), "a cut at the copy behind is behind the copy ahead"
    assert reaches(_listed(ahead), _wanted(before))

    log.others(4)
    await _pass(second, lock)
    log.others(1)
    await _pass(first, lock)
    assert await _pinned(first) == await _pinned(second) == {_TABLE: written}


async def test_a_checkpoint_still_records_the_walks_marks(l3: _L3) -> None:
    log, lock, store, pointers = _QuietLog(), _Seqlock(), _Store(), _Pointers()
    l3.put(_rows(4, 50))
    data = log.warmed()
    registry = CollectionRegistry()
    follower, checkpoints = _copy(l3, log, lock, store=store, pointers=pointers, registry=registry)
    assert checkpoints is not None
    await _warm(follower)
    log.others(6)
    await _pass(follower, lock)
    walked = registry.generation_marks.recorded(_TABLE)
    assert walked == f"inc:{log.head}" and await _pinned(follower) == {_TABLE: data}

    await follower.checkpointed()  # the one its first warm made due, if any, written first
    await checkpoints.write(follower.current)
    raw, _ = pointers.entries[checkpoints.base]
    assert Checkpoint.decode(raw).marks == {_TABLE: walked}, "a restart walks the log from inside its retention"


async def test_at_night_size_a_five_row_change_reads_five_rows_and_the_quiet_moves_read_none(l3: _L3) -> None:
    """the change-cost line (``threetears.core.testing.change_costs``' night): marks that follow the data add no read.
    Per change: one keyed read of the changed keys; per quiet pass: nothing from L3 at all (the log answers it)."""
    log, lock = _QuietLog(), _Seqlock()
    night = await asyncio.to_thread(_rows, _NIGHT_SCOPES, _NIGHT_ROWS // _NIGHT_SCOPES)
    await asyncio.to_thread(l3.put, night)
    # the copy holds the night as a start from a checkpoint leaves it (its rows the copy's, its mark adopted): a warm
    # would read the million rows from this test's L3 a row at a time, minutes for nothing this test measures
    shared = await SharedCopy(_TABLES).started()
    await shared.copy.backend.apply([ChangePage(ROWS, _TABLE, night)], whole={_TABLE})
    follower, _ = _copy(l3, log, lock, shared=shared)
    follower.adopt_marks({_TABLE: log.warmed()})
    assert await follower.catch_up()
    assert (l3.rows_read, l3.statements) == (0, 0)

    for records in (1, 7, 30):
        log.others(records)
        await _pass(follower, lock)
    assert (l3.rows_read, l3.statements) == (0, 0), "a quiet move reads nothing from L3"

    changed = [(f"S{n:02d}", n) for n in range(5)]
    l3.put(pa.table({"state": [s for s, _ in changed], "geo_id": [g for _, g in changed], "votes": [5] * 5}))
    token = log.commit(changed)
    await _pass(follower, lock)
    assert l3.rows_read == 5, "rows read equal rows changed"
    assert l3.statements <= 1
    log.others(3)
    await _pass(follower, lock)
    assert l3.rows_read == 5
    assert follower.marks() == await _pinned(follower) == {_TABLE: token}


# --- quiet-time cleanup's own record is never a copy's mark (run 27) ---------------------------------------------------
# Evidence (cobalt dev 2026-12-15, reports' diagnosis run 27): quiet cleanup deleted superseded lsf_projections versions
# about 9.7 times a second, each delete a record of the table naming its floor and no commit. A copy's start took the
# table's newest record, cleanup's included, as its data mark, and nothing moved it on a cleanup record after: two
# copies of identical rows started 86 s apart held 952022 and 962963, and every cut listed at one was refused by the
# other (FullBelowSetError). The real epoch log and reader here: the newest data record is read by the same keyed read
# as the newest, from the field the writer names on a cleanup record (epoch_body_naming_data).

#: the floor quiet cleanup's delete names: any row epoch
_CLEANUP_FLOOR = 7


async def test_a_cleanup_commit_moves_no_copys_mark(l3: _L3) -> None:
    """Flips if a copy started after a cleanup-only commit takes that commit as its data mark, or a copy that walks one
    moves its mark onto it: A started before it and B after must hold the same mark, the data's commit T1."""
    bus = FakeNatsClient()
    source, reader, lock = EpochGenerationSource(bus), EpochGenerationReader(bus), _Seqlock()
    l3.put(_rows(4, 50))
    written = await source.advance_with_change(_TABLE, [ChangedRow(ids=["S01", "1"])])
    (first, _), (second, _) = _copy(l3, reader, lock), _copy(l3, reader, lock)
    await _warm(first)
    assert first.marks() == {_TABLE: written}

    swept = await source.advance_with_change(_TABLE, [ChangedRow(ids=["S02", "2"])], cleanup_floor=_CLEANUP_FLOOR)
    assert _count(swept) > _count(written)
    await _warm(second)
    assert first.marks() == second.marks() == {_TABLE: written}, "a copy started past cleanup's record holds the data's"

    await _pass(first, lock)
    await _pass(second, lock)
    assert first.marks() == second.marks() == {_TABLE: written}, "walking cleanup's record moves no copy's mark"
    pinned = await _pinned(first), await _pinned(second)
    assert pinned[0] == pinned[1] == {_TABLE: written}
    assert reaches(_listed(pinned[0]), _wanted(pinned[1])) and reaches(_listed(pinned[1]), _wanted(pinned[0]))

    again = await source.advance_with_change(_TABLE, [ChangedRow(ids=["S03", "3"])], cleanup_floor=_CLEANUP_FLOOR)
    l3.put(pa.table({"state": ["S01"], "geo_id": [1], "votes": [9]}))
    data = await source.advance_with_change(_TABLE, [ChangedRow(ids=["S01", "1"])])
    assert _count(written) < _count(again) < _count(data)
    await _pass(first, lock)
    await _pass(second, lock)
    assert first.marks() == second.marks() == {_TABLE: data}, "a record a reader sees still moves both"
