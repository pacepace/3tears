"""StandingRows: a table's standing rows read cold once, then kept by each changed row read by its whole key.

And follow-since: a cold read taken before the follow is followed from the generation read just before it, so a row
written between the two is read by key, not missed until a restart.
"""

from __future__ import annotations

import asyncio
import gc
import random
import tracemalloc
from collections.abc import Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest

from threetears.core import frozen_state
from threetears.core.collections.epoch_change import ChangedRow
from threetears.core.collections.registry import CacheInvalidationMessage, CollectionRegistry
from threetears.core.testing._asyncio_internals import timed_handles
from threetears.core.testing.calibrate import best_seconds_interleaved, budget_problem
from threetears.core.testing.keyed_statements import bound_values
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import (
    EpochGenerationReader,
    EpochGenerationSource,
    RowFollower,
    Standing,
    StandingRows,
    cold_read_generations,
    follow_since,
)

_TABLE = "agents"


# parity-exempt: answers the keyed read's fetch(sql, *params) over an in-memory agents table, no pool protocol
class _FakeAgentsDb:
    """the agents table, answering a keyed read (``t."customer_id", t."id"`` bound as text arrays) by its keys."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {(row["customer_id"], row["id"]): dict(row) for row in rows}
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.fail_next = 0

    async def answers_from_yugabyte(self) -> bool:
        """a PostgreSQL reader's: its keyed batches bounded beside their keys, and the question sent nowhere."""
        return False

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("database unreachable")
        assert f"FROM {_TABLE} AS t" in sql or f'FROM "{_TABLE}" AS t' in sql, sql
        if len(params) == 1:
            # a slice's read by the key's leading part (the customers bound as one text array)
            customers = {UUID(customer) for customer in bound_values(sql, params, 1)}
            return [dict(row) for (customer, _), row in self.rows.items() if customer in customers]
        customers_bound, agents = bound_values(sql, params, 1), bound_values(sql, params, 2)
        named = {(UUID(customer), UUID(agent)) for customer, agent in zip(customers_bound, agents, strict=True)}
        return [dict(row) for key, row in self.rows.items() if key in named]


async def _no_slice(reach: Mapping[str, str]) -> None:
    raise AssertionError(f"no slice is read here: {dict(reach)}")


def _agent(customer: UUID | None = None, *, deleted: bool = False) -> dict[str, Any]:
    return {"customer_id": customer or uuid4(), "id": uuid4(), "is_deleted": deleted, "name": "a"}


def _standing() -> Standing:
    return Standing(
        table=_TABLE,
        key=("customer_id", "id"),
        key_types=("uuid", "uuid"),
        held=("is_deleted",),
        member=lambda row: not row["is_deleted"],
    )


class _Cold:
    """the caller's cold read: every row of the table, counted."""

    def __init__(self, db: _FakeAgentsDb) -> None:
        self.db = db
        self.calls = 0

    async def __call__(self) -> list[dict[str, Any]]:
        self.calls += 1
        return self.rows()

    def rows(self) -> list[dict[str, Any]]:
        return [{"customer_id": c, "id": i, "is_deleted": r["is_deleted"]} for (c, i), r in self.db.rows.items()]


def _set(db: _FakeAgentsDb, cold: _Cold, bus: FakeNatsClient | None = None) -> StandingRows:
    return StandingRows(
        db, _standing(), cold=cold, generations=EpochGenerationReader(bus or FakeNatsClient()), name="test-agents"
    )


def _changed(row: Mapping[str, Any]) -> CacheInvalidationMessage:
    return CacheInvalidationMessage(table=_TABLE, ids=[f"{row['customer_id']}", f"{row['id']}"])


async def test_the_set_is_read_whole_only_cold_and_each_change_by_its_whole_key() -> None:
    """Flips if a question after the first reads the table whole again, a changed row is read by less than its whole
    key (its customer's every row), or a row that stopped standing is still held."""
    standing, gone = _agent(), _agent()
    db = _FakeAgentsDb([standing, gone, _agent(deleted=True)])
    cold = _Cold(db)
    rows = _set(db, cold)

    assert await rows.count() == 2
    added = _agent(standing["customer_id"])
    db.rows[(added["customer_id"], added["id"])] = added
    db.rows[(gone["customer_id"], gone["id"])]["is_deleted"] = True
    rows.rows.on_row(_TABLE, _changed(added))
    rows.rows.on_row(_TABLE, _changed(gone))
    await rows.settled()

    assert await rows.keys() == sorted([(standing["customer_id"], standing["id"]), (added["customer_id"], added["id"])])
    assert cold.calls == 1
    assert len(db.statements) == 2
    for sql, params in db.statements:
        assert len(bound_values(sql, params, 1)) == len(bound_values(sql, params, 2)) == 1, "one row, its whole key"


async def test_a_slice_is_read_by_its_prefix_and_nothing_else_held_moves() -> None:
    """Flips if a slice a load or a clear reaches (a customer's key prefix) drops the set or reads it cold (decision 33),
    reads the table past the slice, leaves a row held under it that is gone, misses one added under it, or touches a row
    held outside it."""
    customer, other = uuid4(), uuid4()
    kept, gone, outside = _agent(customer), _agent(customer), _agent(other)
    db = _FakeAgentsDb([kept, gone, outside])
    cold = _Cold(db)
    rows = _set(db, cold)
    assert await rows.count() == 3
    del db.rows[(gone["customer_id"], gone["id"])]
    added = _agent(customer)
    db.rows[(added["customer_id"], added["id"])] = added
    # a change outside the slice, heard by no one: the slice's read must not pick it up
    db.rows[(outside["customer_id"], outside["id"])]["is_deleted"] = True
    db.statements.clear()

    rows.rows.on_partition(_TABLE, {"customer_id": str(customer)})
    await rows.settled()

    assert await rows.keys() == sorted([(customer, kept["id"]), (customer, added["id"]), (other, outside["id"])]), (
        "the slice's rows as they stand now; the row outside it as held"
    )
    assert cold.calls == 1, "never read cold for a slice"
    assert len(db.statements) == 1 and db.statements[0][1] == ([str(customer)],), "one read, by the slice's prefix"


async def test_a_change_heard_before_the_cold_read_is_not_read() -> None:
    """Flips if a changed row heard before the set holds anything is read by key (the cold read will see it)."""
    db = _FakeAgentsDb([_agent()])
    rows = _set(db, _Cold(db))
    rows.rows.on_row(_TABLE, _changed(next(iter(db.rows.values()))))
    await rows.settled()
    assert db.statements == []


async def test_a_failed_change_read_is_read_again_before_the_next_answer() -> None:
    """Flips if a changed row whose read failed is answered as it stood (a set known to have missed a row), or if the
    second failure is swallowed rather than reaching the caller."""
    row = _agent()
    db = _FakeAgentsDb([row])
    rows = _set(db, _Cold(db))
    assert await rows.count() == 1

    db.rows[(row["customer_id"], row["id"])]["is_deleted"] = True
    db.fail_next = 1
    rows.rows.on_row(_TABLE, _changed(row))
    await rows.settled()
    assert await rows.count() == 0, "the missed row is read again first"

    db.rows[(row["customer_id"], row["id"])]["is_deleted"] = False
    db.fail_next = 2
    rows.rows.on_row(_TABLE, _changed(row))
    await rows.settled()
    with pytest.raises(OSError, match="unreachable"):
        await rows.count()


async def test_a_reset_reads_cold_at_the_next_question() -> None:
    """Flips if a table dropped whole (an operator's reset) keeps answering what was held, or reads whole at once."""
    db = _FakeAgentsDb([_agent()])
    cold = _Cold(db)
    rows = _set(db, cold)
    assert await rows.count() == 1
    db.rows.clear()
    rows.on_table_dropped()
    assert cold.calls == 1
    assert await rows.count() == 0
    assert cold.calls == 2


async def test_a_cold_read_starts_from_nothing_never_from_what_was_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if the cold read starts its set from what was held before it (705e70008): its set is its own build's
    alone. ``sorted_map_steps`` always ends on the finished map, so the build is made to end on none here: the only way
    the starting point shows. Before 705e70008 the rows held before the reset were answered."""
    db = _FakeAgentsDb([_agent()])
    cold = _Cold(db)
    rows = _set(db, cold)
    assert await rows.count() == 1
    rows.on_table_dropped()

    def no_map(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        yield None

    monkeypatch.setattr("threetears.epoch.standing_rows.sorted_map_steps", no_map)
    assert await rows.count() == 0
    assert cold.calls == 2


async def test_cold_reads_counts_each_cold_read_and_no_followed_change() -> None:
    """Flips if cold_reads does not move at the first question and the first after a reset (the hub's derived counts
    rebuild from held() when it moves), moves at a reset before its question reads cold, or moves at a followed
    change."""
    row = _agent()
    db = _FakeAgentsDb([row])
    rows = _set(db, _Cold(db))
    assert rows.cold_reads == 0
    assert await rows.count() == 1
    assert rows.cold_reads == 1
    added = _agent(row["customer_id"])
    db.rows[(added["customer_id"], added["id"])] = added
    rows.rows.on_row(_TABLE, _changed(added))
    await rows.settled()
    assert await rows.count() == 2
    assert rows.cold_reads == 1, "a followed change is no cold read"
    rows.on_table_dropped()
    assert rows.cold_reads == 1, "the reset reads nothing; its next question reads cold"
    assert await rows.count() == 2
    assert rows.cold_reads == 2


async def test_the_rows_are_read_by_key_and_judged_again() -> None:
    """Flips if the rows are read other than by the held keys, a page's worth a statement, or a row that stopped
    standing after it was held is answered."""
    customer = uuid4()
    held = [_agent(customer) for _ in range(5)]
    db = _FakeAgentsDb(held)
    rows = _set(db, _Cold(db))
    await rows.count()
    db.rows[(held[0]["customer_id"], held[0]["id"])]["is_deleted"] = True

    found = await rows.read(("name",), page=2)

    assert [(r["customer_id"], r["id"]) for r in found] == sorted((r["customer_id"], r["id"]) for r in held[1:])
    assert all(r["name"] == "a" for r in found)
    assert [len(bound_values(sql, params, 1)) for sql, params in db.statements] == [2, 2, 1]
    assert await _set(_FakeAgentsDb([]), _Cold(_FakeAgentsDb([]))).read(("name",)) == []


def test_a_standing_declaration_is_checked() -> None:
    def member(row: Mapping[str, Any]) -> bool:
        return True

    with pytest.raises(ValueError, match="one SQL type per key column"):
        Standing(table="t", key=("id",), key_types=(), held=(), member=member)
    with pytest.raises(ValueError, match="not among"):
        Standing(table="t", key=("id",), key_types=("jsonb",), held=(), member=member)
    with pytest.raises(ValueError, match="held already"):
        Standing(table="t", key=("id",), key_types=("uuid",), held=("id",), member=member)
    with pytest.raises(ValueError, match="named 1 key values"):
        _standing().parse(["x"])


async def _wait_for(done: Any) -> None:
    # a follow's first push is judged after the broadcast grace (2 s)
    for _ in range(800):
        if done():
            return
        await asyncio.sleep(0.01)


async def test_a_row_written_between_the_cold_read_and_the_follow_is_read() -> None:
    """Flips if a row written after the set's cold read and before its follow (a process's start sweeps long before
    it follows) is missed until a restart: the follow's first sight would be taken as its mark. Also flips if a row
    written before the cold read is read again by key (the cold read already holds it)."""
    bus = FakeNatsClient()
    writes = EpochGenerationSource(bus)
    before = _agent()
    db = _FakeAgentsDb([before])
    await writes.advance_with_change(_TABLE, [ChangedRow(ids=[f"{before['customer_id']}", f"{before['id']}"])])
    registry = CollectionRegistry()
    registry.configure(l2_client=bus, kv_key_scope="test")
    await registry.start_invalidation_listener(bus)
    rows = _set(db, _Cold(db), bus)
    assert await rows.count() == 1
    # written by another replica between the cold read and the follow; its broadcast went before this set was
    # registered for the rows, so only the change log holds it
    between = _agent()
    db.rows[(between["customer_id"], between["id"])] = between
    await writes.advance_with_change(_TABLE, [ChangedRow(ids=[f"{between['customer_id']}", f"{between['id']}"])])

    rows.follow(registry, EpochGenerationReader(bus))
    try:
        await _wait_for(lambda: db.statements)
        await rows.settled()
    finally:
        await rows.stop()
        await registry.stop_invalidation_listener()

    assert await rows.count() == 2
    assert [[bound_values(sql, params, place) for place in (1, 2)] for sql, params in db.statements] == [
        [[f"{between['customer_id']}"], [f"{between['id']}"]],
    ], "only the row written between is read by key"


async def test_a_set_read_cold_after_its_follow_takes_no_mark_of_its_own() -> None:
    """Flips if a set that starts following before its first question moves the table's mark to its own later cold
    read (a change heard between the follow and that read would then count as never written)."""
    bus = FakeNatsClient()
    registry = CollectionRegistry()
    registry.configure(l2_client=bus, kv_key_scope="test")
    await registry.start_invalidation_listener(bus)
    db = _FakeAgentsDb([_agent()])
    reads: list[str] = []

    class _Reader(EpochGenerationReader):
        async def read(self, table_name: str) -> str | None:
            reads.append(table_name)
            return await super().read(table_name)

    rows = StandingRows(db, _standing(), cold=_Cold(db), generations=_Reader(bus), name="test-agents")
    rows.follow(registry, EpochGenerationReader(bus))
    try:
        assert await rows.count() == 1
    finally:
        await rows.stop()
        await registry.stop_invalidation_listener()
    assert reads == []


async def test_follow_since_moves_a_later_mark_back_and_keeps_an_earlier_one() -> None:
    """Flips if a mark past the cold read's generation is kept (the gap after it is never walked), or an earlier
    mark of another follower is moved forward (that follower's own gap would be skipped)."""
    bus = FakeNatsClient()
    writes = EpochGenerationSource(bus)
    reader = EpochGenerationReader(bus)
    await writes.advance_with_change("a", [ChangedRow(ids=["1"])])
    await writes.advance_with_change("b", [ChangedRow(ids=["1"])])
    cold = await cold_read_generations(reader, ("a", "b"))
    later = await writes.advance_with_change("a", [ChangedRow(ids=["2"])])
    registry = CollectionRegistry()
    marks = registry.generation_marks
    for table in ("a", "b"):
        marks.follow(table)
    marks.adopt_generation("a", later)
    marks.adopt_generation("b", None)

    follow_since(registry, cold)

    assert f"{marks.judge('a', later)}" == "missed", "the mark is back at the cold read's generation"
    assert f"{marks.judge('b', cold['b'])}" == "missed", "a mark taken before the log held any generation is kept"


async def test_a_follow_since_naming_a_table_it_does_not_follow_is_refused() -> None:
    async def read(key: tuple[str, ...]) -> None:
        return None

    follower = RowFollower({}, lambda: None, name="test", key_reads={"a": read}, partition_reads={"a": _no_slice})
    with pytest.raises(ValueError, match="does not follow"):
        follower.follow(CollectionRegistry(), EpochGenerationReader(FakeNatsClient()), since={"b": None})


async def test_each_followed_change_to_what_stands_is_told_once_after_it_is_held() -> None:
    """Flips if a row that starts or stops standing is not told to ``on_change`` (with what was held before and after),
    a row re-written unchanged is told, the cold read is told, a missed row's second read is not told, or the change is
    told before the set holds it (the callback asks the set and must see the change)."""
    kept, leaving = _agent(), _agent()
    db = _FakeAgentsDb([kept, leaving])
    told: list[tuple[tuple[Any, ...], Any, Any, int]] = []
    rows: StandingRows

    async def on_change(
        key: tuple[Any, ...], before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
    ) -> None:
        told.append((key, before, after, await rows.count()))

    rows = StandingRows(
        db,
        _standing(),
        cold=_Cold(db),
        generations=EpochGenerationReader(FakeNatsClient()),
        name="test-agents",
        on_change=on_change,
    )
    assert await rows.count() == 2
    assert told == [], "the cold read is no change"

    joining = _agent()
    db.rows[(joining["customer_id"], joining["id"])] = joining
    db.rows[(leaving["customer_id"], leaving["id"])]["is_deleted"] = True
    rows.rows.on_row(_TABLE, _changed(joining))
    rows.rows.on_row(_TABLE, _changed(leaving))
    rows.rows.on_row(_TABLE, _changed(kept))
    await rows.settled()

    joining_key = (joining["customer_id"], joining["id"])
    leaving_key = (leaving["customer_id"], leaving["id"])
    assert sorted(told, key=lambda t: t[0]) == sorted(
        [
            (joining_key, None, {"customer_id": joining["customer_id"], "id": joining["id"], "is_deleted": False}, 2),
            (leaving_key, {"customer_id": leaving["customer_id"], "id": leaving["id"], "is_deleted": False}, None, 2),
        ],
        key=lambda t: t[0],
    )

    told.clear()
    db.rows[joining_key]["is_deleted"] = True
    db.fail_next = 1
    rows.rows.on_row(_TABLE, _changed(joining))
    await rows.settled()
    assert told == []
    assert await rows.count() == 1, "the missed row is read again first"
    await rows.settled()
    assert [(key, after) for key, _before, after, _n in told] == [(joining_key, None)]


async def test_a_failing_on_change_is_contained_and_the_set_keeps_following() -> None:
    """Flips if a raising ``on_change`` stops the set holding later changes or escapes into the follower's task."""
    db = _FakeAgentsDb([])
    calls: list[tuple[Any, ...]] = []

    async def on_change(
        key: tuple[Any, ...], before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
    ) -> None:
        calls.append(key)
        raise RuntimeError("the consumer's write failed")

    rows = StandingRows(
        db,
        _standing(),
        cold=_Cold(db),
        generations=EpochGenerationReader(FakeNatsClient()),
        name="test-agents",
        on_change=on_change,
    )
    assert await rows.count() == 0
    first, second = _agent(), _agent()
    for row in (first, second):
        db.rows[(row["customer_id"], row["id"])] = row
        rows.rows.on_row(_TABLE, _changed(row))
        await rows.settled()
    assert await rows.count() == 2
    assert len(calls) == 2


async def test_one_followed_change_to_a_large_set_costs_its_key_not_the_set() -> None:
    """Flips if one followed change to a set of 100,000 standing rows (a row added, one re-read unchanged, one let go)
    allocates as if it copied what is held: replaced whole, each change built a new map of every held key (7.9-8.7 MB
    at peak a change at this size), where a change makes anew only its key's path (10-63 KB at peak with its read;
    both measured 2026-12-03). Under the default loop-stall guard: the cold read of 100,000 rows is built in steps
    that each let the loop run."""
    size = 100_000
    # the table and its cold rows are made off the loop: 100,000 rows' setup is the test's, not a turn of the set's
    db = await asyncio.to_thread(lambda: _FakeAgentsDb([_agent() for _ in range(size)]))
    cold_rows = await asyncio.to_thread(_Cold(db).rows)

    async def cold() -> list[dict[str, Any]]:
        return cold_rows

    rows = StandingRows(
        db, _standing(), cold=cold, generations=EpochGenerationReader(FakeNatsClient()), name="test-agents"
    )
    assert await rows.count() == size
    kept, leaving = (dict(db.rows[key]) for key in list(db.rows)[size // 3 : size // 3 + 2])
    joining = _agent()
    db.rows[(joining["customer_id"], joining["id"])] = joining
    db.rows[(leaving["customer_id"], leaving["id"])]["is_deleted"] = True
    allocated: list[int] = []
    tracemalloc.start()
    try:
        for row in (joining, kept, leaving):
            tracemalloc.reset_peak()
            before = tracemalloc.get_traced_memory()[0]
            rows.rows.on_row(_TABLE, _changed(row))
            await rows.settled()
            allocated.append(tracemalloc.get_traced_memory()[1] - before)
    finally:
        tracemalloc.stop()
    assert await rows.count() == size
    assert (joining["customer_id"], joining["id"]) in await rows.keys(lambda row: True)
    assert all(each < 512 * 1024 for each in allocated), f"bytes at peak a change (add, replace, remove): {allocated}"


def _held_from(standing: Standing, rows: list[dict[str, Any]], name: str = "test-cold") -> StandingRows:
    """a standing set whose cold read answers ``rows``; nothing in it reads the pool."""

    async def cold() -> list[dict[str, Any]]:
        return rows

    return StandingRows(None, standing, cold=cold, generations=EpochGenerationReader(FakeNatsClient()), name=name)


class _Touches:
    """how many times the cold build touched a row: judged it, or hashed or compared one of its key's values."""

    def __init__(self) -> None:
        self.count = 0


class _Counted(str):
    """a text key value that counts each hash and comparison made of it."""

    touches: _Touches

    def __hash__(self) -> int:
        self.touches.count += 1
        return str.__hash__(self)

    def __eq__(self, other: object) -> bool:
        self.touches.count += 1
        return str.__eq__(self, other)

    def __lt__(self, other: str) -> bool:
        self.touches.count += 1
        return str.__lt__(self, other)


def _counted(value: str, touches: _Touches) -> _Counted:
    made = _Counted(value)
    made.touches = touches
    return made


#: the most row touches one turn of the loop may take in the cold build: a step is 4,096 rows (judged and hashed, or
#: sorted as one run, about 4,096 x log2(4,096) x 2 comparisons of a two-part key), so a turn takes about 100,000-150,000.
#: The whole build in one turn took about 30,000 x log2(30,000) x 2 = 900,000 at this test's size
_TOUCHES_A_TURN = 300_000


@pytest.mark.parametrize("found_by", [(), ("b",)])
async def test_no_turn_of_the_cold_build_touches_more_than_a_bounded_slice_of_rows(found_by: tuple[str, ...]) -> None:
    """Flips if one turn of the event loop judges, hashes or compares more than a step's worth of the cold read's rows:
    the cold build of 30,000 rows must let the loop run between bounded steps (counted, not timed), and still hold
    every row. With a found-by column declared, its lookup is built in such steps too."""
    touches = _Touches()
    size = 30_000

    def member(row: Mapping[str, Any]) -> bool:
        touches.count += 1
        return bool(row["keep"])

    standing = Standing(
        table="t",
        key=("a", "b"),
        key_types=("text", "text"),
        held=("keep",),
        member=member,
        found_by=found_by,
        found_by_types=("text",) * len(found_by),
    )
    cold_rows = [
        {"a": _counted(f"c{n % 97:03d}", touches), "b": _counted(f"r{n:06d}", touches), "keep": True}
        for n in range(size)
    ]
    # read in no order, as a table answers: the sort is the build's to do
    random.Random(size).shuffle(cold_rows)
    rows = _held_from(standing, cold_rows)
    per_turn: list[int] = []

    async def tick() -> None:
        seen = touches.count
        while True:
            await asyncio.sleep(0)
            per_turn.append(touches.count - seen)
            seen = touches.count

    ticker = asyncio.create_task(tick())
    try:
        assert await rows.count() == size
    finally:
        ticker.cancel()
    # the last turn's touches, since the ticker last ran (all of them when the build never let it run)
    per_turn.append(touches.count - sum(per_turn))
    assert max(per_turn) <= _TOUCHES_A_TURN, f"touches in the busiest turn: {max(per_turn)} of {touches.count}"
    assert len(per_turn) >= size // 4_096, f"turns the build let the loop run: {len(per_turn)}"


def _value(kind: str, pick: Any) -> Any:  # noqa: ANN401 -- a key value of any supported type
    """one key value of ``kind``, edges among them."""
    if kind == "uuid":
        made: Any = pick.choice((UUID(int=0), UUID(int=2**128 - 1), UUID(int=pick.randrange(2**16)), uuid4(), uuid4()))
    elif kind == "text":
        made = pick.choice(("", "a", "ab", "b", "Z", "é", "\U0001f600", "a\x00")) + str(pick.randrange(1_000))
    elif kind == "bigint":
        made = pick.choice((-(2**63), 2**63 - 1, 0, -1, pick.randrange(-(2**63), 2**63)))
    else:
        made = pick.choice((-(2**31), 2**31 - 1, 0, -1, pick.randrange(-(2**31), 2**31)))
    return made


def _table_and_whole(
    standing: Standing, key_types: tuple[str, ...], size: int
) -> tuple[list[dict[str, Any]], list[tuple[tuple[Any, ...], dict[str, Any]]]]:
    """``size`` rows of generated keys (a tenth of them read again, later, with another value), and what one dict of
    the standing ones holds, sorted by key."""
    pick = random.Random(f"{key_types}-{size}")
    cold_rows = [
        {column: _value(kind, pick) for column, kind in zip(standing.key, key_types, strict=True)}
        | {"keep": n % 7 != 3, "v": n}
        for n in range(size)
    ]
    # a key read twice: the later row is the one held
    cold_rows += [dict(row, v=-n) for n, row in enumerate(cold_rows[: size // 10])]
    whole: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in cold_rows:
        if standing.member(row):
            whole[standing.key_of(row)] = dict(row)
    return cold_rows, sorted(whole.items())


@pytest.mark.parametrize(
    "key_types",
    [
        ("uuid",),
        ("uuid", "uuid"),
        ("text",),
        ("bigint",),
        ("integer",),
        ("text", "bigint"),
        ("uuid", "text"),
        ("bigint", "uuid"),
        ("integer", "integer", "uuid"),
    ],
)
async def test_the_cold_build_holds_what_one_whole_dict_would_in_key_order(key_types: tuple[str, ...]) -> None:
    """Flips if the cold build, made in steps, holds other rows or another order than one dict of the standing rows
    (the last row read for a key kept, as a dict keeps it) sorted by key, for any key the set supports: UUIDs in their
    own order (as their ints), text, negative integers, and keys of several columns."""
    key = tuple(f"k{n}" for n in range(len(key_types)))
    standing = Standing(
        table="t", key=key, key_types=key_types, held=("keep", "v"), member=lambda row: bool(row["keep"])
    )
    for size in (0, 1, 64, 65, 4_097, 12_000):
        # the table and the whole dict it is held against are made off the loop: setup, not a turn of the set's
        cold_rows, expected = await asyncio.to_thread(_table_and_whole, standing, key_types, size)
        rows = _held_from(standing, cold_rows)
        assert list((await rows.held()).items()) == expected, f"{key_types} at {size} rows"
        assert await rows.keys() == [each for each, _row in expected]
        assert await rows.count() == len(expected)


async def test_a_reset_heard_during_the_cold_read_reads_cold_again_at_the_next_question() -> None:
    """Flips if a table reset heard while the cold read runs (its rows may predate the reset) is forgotten when the
    read ends: the next question must read cold again."""
    db = _FakeAgentsDb([_agent()])
    calls: list[int] = []

    async def cold() -> list[dict[str, Any]]:
        calls.append(1)
        if len(calls) == 1:
            rows.on_table_dropped()
        return _Cold(db).rows()

    rows = StandingRows(db, _standing(), cold=cold, generations=EpochGenerationReader(FakeNatsClient()), name="t")
    assert await rows.count() == 1
    assert await rows.count() == 1
    assert len(calls) == 2


async def test_holds_answers_whether_one_key_stands_as_the_set_changes() -> None:
    """Flips if ``holds`` answers a held key absent or an absent one held, misses a row a followed change added or
    still answers one it let go, or answers from what was held before a reset (the next question reads cold)."""
    standing, absent = _agent(), _agent()
    db = _FakeAgentsDb([standing, _agent(deleted=True)])
    cold = _Cold(db)
    rows = _set(db, cold)
    deleted = next(key for key, row in db.rows.items() if row["is_deleted"])

    assert await rows.holds((standing["customer_id"], standing["id"])) is True
    assert await rows.holds((absent["customer_id"], absent["id"])) is False
    assert await rows.holds(deleted) is False, "a row that does not stand is not held"
    assert cold.calls == 1, "the first question reads cold"

    added = _agent(standing["customer_id"])
    db.rows[(added["customer_id"], added["id"])] = added
    rows.rows.on_row(_TABLE, _changed(added))
    await rows.settled()
    assert await rows.holds((added["customer_id"], added["id"])) is True, "after a followed insert"

    db.rows[(standing["customer_id"], standing["id"])]["is_deleted"] = True
    rows.rows.on_row(_TABLE, _changed(standing))
    await rows.settled()
    assert await rows.holds((standing["customer_id"], standing["id"])) is False, "after a followed delete"

    del db.rows[(added["customer_id"], added["id"])]
    db.rows[(absent["customer_id"], absent["id"])] = absent
    rows.on_table_dropped()
    assert await rows.holds((absent["customer_id"], absent["id"])) is True, "read cold again after the reset"
    assert await rows.holds((added["customer_id"], added["id"])) is False
    assert cold.calls == 2
    assert len(db.statements) == 2, "only the two followed rows were read by key"


async def test_holds_answers_a_one_column_key_as_its_tuple() -> None:
    """Flips if a set keyed by one column is not asked by that key's one-part tuple (the hub's tool pods, by ``id``)."""
    standing = Standing(table="pods", key=("id",), key_types=("uuid",), held=("on",), member=lambda row: row["on"])
    on, off = uuid4(), uuid4()
    rows = _held_from(standing, [{"id": on, "on": True}, {"id": off, "on": False}])
    assert await rows.holds((on,)) is True
    assert await rows.holds((off,)) is False
    assert await rows.holds((uuid4(),)) is False


async def test_holds_refuses_a_key_of_another_shape_before_reading_anything() -> None:
    """Flips if a key not shaped as the set is keyed (a bare value, too few or too many parts, a part of another type:
    the id's text for a UUID) answers False quietly, where it can never be held, or reads the table cold first."""
    db = _FakeAgentsDb([_agent()])
    cold = _Cold(db)
    rows = _set(db, cold)
    customer, agent = next(iter(db.rows))
    for wrong in (agent, (agent,), (customer, agent, agent), (customer, str(agent)), [customer, agent]):
        with pytest.raises(ValueError, match=r"holds\(\) takes the whole key"):
            await rows.holds(wrong)  # type: ignore[arg-type]  # the wrong shapes are the test
    assert cold.calls == 0
    texts = Standing(table="t", key=("a", "n"), key_types=("text", "bigint"), held=(), member=lambda row: True)
    named = _held_from(texts, [{"a": "x", "n": 1}])
    assert await named.holds(("x", 1)) is True
    with pytest.raises(ValueError, match="whole key"):
        await named.holds(("x", "1"))


async def _holds_touches(size: int) -> tuple[int, int]:
    """the key-value touches (hashes and comparisons) one ``holds`` takes in a set of ``size`` two-part text keys: of a
    held key, and of one never held."""
    touches = _Touches()
    standing = Standing(table="t", key=("a", "b"), key_types=("text", "text"), held=(), member=lambda row: True)
    cold_rows = [{"a": _counted(f"c{n % 97:03d}", touches), "b": _counted(f"r{n:06d}", touches)} for n in range(size)]
    rows = _held_from(standing, cold_rows)
    assert await rows.count() == size
    measured: list[int] = []
    for probe, expected in (((f"c{(size // 2) % 97:03d}", f"r{size // 2:06d}"), True), (("c050", "r-absent"), False)):
        key = (_counted(probe[0], touches), _counted(probe[1], touches))
        touches.count = 0
        assert await rows.holds(key) is expected
        measured.append(touches.count)
    return measured[0], measured[1]


async def test_holds_touches_a_path_of_the_set_not_its_every_row() -> None:
    """Flips if ``holds`` walks the held rows (as ``count(where=key == ...)`` does): asked of sets of 1,000 and 10,000
    rows, a lookup down the held map touches about log n key values at both sizes (counted, not timed), where a walk
    touches every row, ten times as many at the larger size."""
    small, large = await _holds_touches(1_000), await _holds_touches(10_000)
    for at_small, at_large in zip(small, large, strict=True):
        assert at_large < 500, f"touches at 10,000 rows (held, absent): {large}"
        assert at_large <= 3 * at_small, f"touches at 1,000 rows {small} against 10,000 rows {large}"


def _owned() -> Standing:
    """the agents, findable by their id (a key column) and their owner (a held column, NULL for some)."""
    return Standing(
        table=_TABLE,
        key=("customer_id", "id"),
        key_types=("uuid", "uuid"),
        held=("is_deleted", "owner"),
        member=lambda row: not row["is_deleted"],
        found_by=("id", "owner"),
        found_by_types=("uuid", "text"),
    )


def _owned_set(db: _FakeAgentsDb, calls: list[int] | None = None) -> StandingRows:
    """a set of ``_owned`` over ``db``, its cold read every row's held columns (each call counted in ``calls``)."""

    async def cold() -> list[dict[str, Any]]:
        if calls is not None:
            calls.append(1)
        return [{column: row[column] for column in _owned().columns} for row in db.rows.values()]

    return StandingRows(db, _owned(), cold=cold, generations=EpochGenerationReader(FakeNatsClient()), name="owned")


def _owner_row(
    customer: UUID, owner: str | None, *, agent: UUID | None = None, deleted: bool = False
) -> dict[str, Any]:
    return {"customer_id": customer, "id": agent or uuid4(), "is_deleted": deleted, "owner": owner, "name": "a"}


def test_a_found_by_declaration_is_checked() -> None:
    """Flips if a found-by column the set could not keep a lookup of is accepted: one it does not hold, one without its
    own type (or of a type the set does not know), one named twice, or a key column declared as another type."""

    def member(row: Mapping[str, Any]) -> bool:
        return True

    def declared(found_by: tuple[str, ...], found_by_types: tuple[str, ...]) -> Standing:
        return Standing(
            table="t",
            key=("id",),
            key_types=("uuid",),
            held=("owner",),
            member=member,
            found_by=found_by,
            found_by_types=found_by_types,
        )

    with pytest.raises(ValueError, match="one SQL type per found-by column"):
        declared(("owner",), ())
    with pytest.raises(ValueError, match="not among"):
        declared(("owner",), ("jsonb",))
    with pytest.raises(ValueError, match="neither key nor held"):
        declared(("name",), ("text",))
    with pytest.raises(ValueError, match="named twice"):
        declared(("owner", "owner"), ("text", "text"))
    with pytest.raises(ValueError, match="other than as keyed"):
        declared(("id",), ("text",))
    assert declared(("id", "owner"), ("uuid", "text")).found_by == ("id", "owner")


async def test_found_by_answers_every_match_in_key_order() -> None:
    """Flips if ``found_by`` misses a row of the value, answers one of another value, assumes one row a value (a second
    with the same value answered alone, or raising), answers out of key order, answers a row that does not stand, or
    finds a row whose column is NULL; or if a value no row has answers other than empty."""
    customer, other = uuid4(), uuid4()
    first, second, third = _owner_row(customer, "ann"), _owner_row(other, "ann"), _owner_row(customer, "bob")
    unowned, gone = _owner_row(customer, None), _owner_row(customer, "ann", deleted=True)
    db = _FakeAgentsDb([first, second, third, unowned, gone])
    rows = _owned_set(db)

    def key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        return (row["customer_id"], row["id"])

    assert await rows.found_by("owner", "ann") == sorted([key(first), key(second)])
    assert await rows.found_by("owner", "bob") == [key(third)]
    assert await rows.found_by("owner", "nobody") == []
    assert await rows.found_by("owner", "") == []
    assert await rows.found_by("id", first["id"]) == [key(first)]
    assert await rows.found_by("id", unowned["id"]) == [key(unowned)], "a NULL owner is no bar to its other lookups"
    assert await rows.found_by("id", gone["id"]) == [], "a row that does not stand is not found"
    # the same id under two customers: both are answered, in key order, and neither is an error
    twin = _owner_row(other, "bob", agent=first["id"])
    db.rows[key(twin)] = twin
    rows.rows.on_row(_TABLE, _changed(twin))
    await rows.settled()
    assert await rows.found_by("id", first["id"]) == sorted([key(first), key(twin)])
    assert await rows.held_row(key(twin)) == {
        "customer_id": other,
        "id": first["id"],
        "is_deleted": False,
        "owner": "bob",
    }
    assert await rows.held_row(key(gone)) is None
    assert await rows.held_row((uuid4(), uuid4())) is None


async def test_found_by_refuses_an_undeclared_column_or_a_value_of_another_type_before_reading_anything() -> None:
    """Flips if ``found_by`` answers a column its Standing did not declare (by walking the held rows, or quietly
    empty), answers a value of another type than its column's (the id's text for a UUID, None) quietly, or reads the
    table cold first; or if ``held_row`` takes a key of another shape."""
    db = _FakeAgentsDb([_owner_row(uuid4(), "ann")])
    calls: list[int] = []
    rows = _owned_set(db, calls)
    customer, agent = next(iter(db.rows))
    with pytest.raises(ValueError, match=r"declares found_by \('id', 'owner'\), never a walk; 'is_deleted'"):
        await rows.found_by("is_deleted", False)
    with pytest.raises(ValueError, match="never a walk"):
        await rows.found_by("customer_id", customer)
    for column, wrong in (("id", str(agent)), ("id", None), ("owner", None), ("owner", 1)):
        with pytest.raises(ValueError, match=r"takes a value of its type"):
            await rows.found_by(column, wrong)
    with pytest.raises(ValueError, match=r"held_row\(\) takes the whole key"):
        await rows.held_row((agent,))
    assert calls == []
    undeclared = _held_from(_standing(), [{"customer_id": customer, "id": agent, "is_deleted": False}])
    with pytest.raises(ValueError, match=r"declares found_by \(\), never a walk"):
        await undeclared.found_by("id", agent)


async def test_a_held_value_of_another_type_than_declared_is_refused_and_nothing_is_replaced() -> None:
    """Flips if a found-by column's held value of another type than declared is kept (a lookup of two types cannot be
    ordered, and would answer neither), or if refusing it at a followed change leaves the held rows and the lookup
    apart (the row held, its lookup entry not)."""
    customer = uuid4()
    kept = _owner_row(customer, "ann")
    db = _FakeAgentsDb([kept])
    rows = _owned_set(db)
    assert await rows.found_by("owner", "ann") == [(customer, kept["id"])]
    wrong = _owner_row(customer, 7)  # type: ignore[arg-type]  # the wrong type is the test
    db.rows[(customer, wrong["id"])] = wrong
    rows.rows.on_row(_TABLE, _changed(wrong))
    await rows.settled()
    with pytest.raises(ValueError, match="not a str"):
        await rows.holds((customer, wrong["id"]))
    del db.rows[(customer, wrong["id"])]
    assert await rows.holds((customer, wrong["id"])) is False, "read again once it is gone, nothing held of it"
    assert await rows.found_by("owner", "ann") == [(customer, kept["id"])]
    cold_wrong = _owned_set(_FakeAgentsDb([_owner_row(customer, 7)]))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a str"):
        await cold_wrong.count()


def _walked(held: Mapping[tuple[Any, ...], Mapping[str, Any]], column: str, value: Any) -> list[tuple[Any, ...]]:  # noqa: ANN401
    """what ``found_by`` must answer, by a walk of every held row."""
    return sorted(key for key, row in held.items() if row[column] == value)


async def test_found_by_never_drifts_from_a_walk_of_the_held_rows() -> None:
    """Flips if, after a long random mix of followed inserts, owner changes (to and from NULL), deletes, rows that
    stop and start standing, failed reads read again, slices a load or a clear reaches and resets, any found-by answer
    differs from a walk of ``held()``: the lookup is kept at each place the held rows are, from the row before and the
    row after, or it drifts."""
    pick = random.Random(966)
    customers = [uuid4() for _ in range(4)]
    owners: list[str | None] = ["ann", "bob", "cy", "dee", None]
    db = _FakeAgentsDb([_owner_row(pick.choice(customers), pick.choice(owners)) for _ in range(40)])
    rows = _owned_set(db)
    assert await rows.count() == 40
    ids_seen = {agent for _customer, agent in db.rows}
    checked = 0
    for step in range(1_500):
        roll = pick.random()
        if roll < 0.25 or not db.rows:
            # an insert; now and then an id already seen under another customer
            agent = pick.choice(sorted(ids_seen)) if pick.random() < 0.1 else uuid4()
            row = _owner_row(pick.choice(customers), pick.choice(owners), agent=agent)
            db.rows[(row["customer_id"], row["id"])] = row
            ids_seen.add(agent)
            rows.rows.on_row(_TABLE, _changed(row))
        elif roll < 0.55:
            key = pick.choice(sorted(db.rows))
            db.rows[key]["owner"] = pick.choice(owners)
            rows.rows.on_row(_TABLE, _changed(db.rows[key]))
        elif roll < 0.68:
            key = pick.choice(sorted(db.rows))
            db.rows[key]["is_deleted"] = not db.rows[key]["is_deleted"]
            rows.rows.on_row(_TABLE, _changed(db.rows[key]))
        elif roll < 0.80:
            key = pick.choice(sorted(db.rows))
            gone = db.rows.pop(key)
            rows.rows.on_row(_TABLE, _changed(gone))
        elif roll < 0.86:
            # a load reaches a customer's slice: several of its rows changed, unheard one by one
            customer = pick.choice(customers)
            for key in [key for key in sorted(db.rows) if key[0] == customer]:
                if pick.random() < 0.5:
                    db.rows[key]["owner"] = pick.choice(owners)
                elif pick.random() < 0.3:
                    del db.rows[key]
            added = _owner_row(customer, pick.choice(owners))
            db.rows[(customer, added["id"])] = added
            ids_seen.add(added["id"])
            rows.rows.on_partition(_TABLE, {"customer_id": str(customer)})
        elif roll < 0.89:
            # a reset: the table rewritten unheard, read cold at the next question
            for key in sorted(db.rows):
                db.rows[key]["owner"] = pick.choice(owners)
            rows.on_table_dropped()
        else:
            # a change whose read fails: read again before the next answer
            key = pick.choice(sorted(db.rows))
            db.rows[key]["owner"] = pick.choice(owners)
            db.fail_next = 1
            rows.rows.on_row(_TABLE, _changed(db.rows[key]))
        await rows.settled()
        if step % 5 == 0:
            held = await rows.held()
            for owner in owners:
                if owner is not None:
                    assert await rows.found_by("owner", owner) == _walked(held, "owner", owner), f"step {step}"
            for agent in sorted(ids_seen):
                assert await rows.found_by("id", agent) == _walked(held, "id", agent), f"step {step}"
            checked += 1
    held = await rows.held()
    assert held, "the mix ends with rows standing"
    found = [key for owner in owners if owner is not None for key in await rows.found_by("owner", owner)]
    assert sorted(found) == sorted(key for key, row in held.items() if row["owner"] is not None), (
        "every row with an owner is found by it once, and none without"
    )
    assert checked == 300


async def _found_by_touches(size: int) -> int:
    """the value touches (hashes and comparisons) one ``found_by`` takes in a set of ``size`` rows each with its own
    owner (text): of a value one row has."""
    touches = _Touches()
    standing = Standing(
        table="t",
        key=("a", "b"),
        key_types=("text", "text"),
        held=("o",),
        member=lambda row: True,
        found_by=("o",),
        found_by_types=("text",),
    )
    cold_rows = [
        {"a": f"c{n % 97:03d}", "b": f"r{n:06d}", "o": _counted(f"o{(n * 7919) % size:06d}", touches)}
        for n in range(size)
    ]
    rows = _held_from(standing, cold_rows)
    assert await rows.count() == size
    probe = _counted(f"o{size // 2:06d}", touches)
    touches.count = 0
    assert len(await rows.found_by("o", probe)) == 1
    return touches.count


async def test_found_by_touches_a_path_of_its_lookup_not_every_held_row() -> None:
    """Flips if ``found_by`` walks the held rows (as ``keys(where=row[column] == value)`` does): asked of sets of 1,000
    and 10,000 rows for a value one row has, a range read of its lookup touches about log n values at both sizes
    (counted, not timed), where a walk touches every row, ten times as many at the larger size."""
    small, large = await _found_by_touches(1_000), await _found_by_touches(10_000)
    assert large < 500, f"touches at 10,000 rows: {large}"
    assert large <= 3 * small, f"touches at 1,000 rows {small} against 10,000 rows {large}"


async def test_a_set_that_declares_no_found_by_column_builds_no_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a set whose Standing declares no found-by column pays for one: a second map built at its cold read, or
    a second map changed at a followed change. One declared column costs one of each."""
    built: list[int] = []
    changed: list[int] = []
    steps = frozen_state.sorted_map_steps
    set_one = frozen_state.SortedMap.set

    def counted_steps(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        built.append(1)
        return steps(*args, **kwargs)

    def counted_set(self: Any, key: Any, value: Any) -> Any:  # noqa: ANN401
        changed.append(1)
        return set_one(self, key, value)

    monkeypatch.setattr("threetears.epoch.standing_rows.sorted_map_steps", counted_steps)
    monkeypatch.setattr(frozen_state.SortedMap, "set", counted_set)
    for standing, maps in ((_standing(), 1), (_owned(), 3)):
        customer = uuid4()
        db = _FakeAgentsDb([_owner_row(customer, "ann")])

        async def cold(db: _FakeAgentsDb = db) -> list[dict[str, Any]]:
            return [dict(row) for row in db.rows.values()]

        rows = StandingRows(db, standing, cold=cold, generations=EpochGenerationReader(FakeNatsClient()), name="n")
        built.clear()
        assert await rows.count() == 1
        assert len(built) == maps, f"maps built at the cold read for {standing.found_by}"
        added = _owner_row(customer, "bob")
        db.rows[(customer, added["id"])] = added
        changed.clear()
        rows.rows.on_row(_TABLE, _changed(added))
        await rows.settled()
        assert len(changed) == maps, f"maps changed at a followed insert for {standing.found_by}"


def _packed_order(key: tuple[Any, ...], kinds: tuple[str, ...]) -> int:
    """the oracle: the one int the cold build sorted a key of UUIDs and integers by before UUID keys of any width had a
    shape of their own (each part in its own fixed width, an integer offset to be non-negative), copied here as it was."""
    widths = {"uuid": (128, 0), "bigint": (64, 2**63), "integer": (64, 2**63)}
    value = 0
    for part, kind in zip(key, kinds, strict=True):
        width, offset = widths[kind]
        value = value << width | ((part.int if kind == "uuid" else part) + offset)
    return value


def _uuid_table(key: tuple[str, ...], size: int) -> tuple[list[dict[str, Any]], list[tuple[Any, ...]]]:
    """``size`` rows keyed by ``key``'s UUIDs (edges among them), and their keys in the oracle's order."""
    kinds = ("uuid",) * len(key)
    pick = random.Random(f"uuid-width-{len(key)}-{size}")
    cold_rows = [{column: _value("uuid", pick) for column in key} | {"v": n} for n in range(size)]
    held_keys = {tuple(row[column] for column in key) for row in cold_rows}
    expected = sorted(held_keys, key=lambda each: _packed_order(each, kinds))
    assert expected == sorted(held_keys), "the oracle orders as the UUIDs do"
    return cold_rows, expected


@pytest.mark.parametrize("width", [1, 2, 3, 4])
async def test_a_key_of_uuids_of_any_width_is_held_in_the_order_the_packed_loop_gave(width: int) -> None:
    """Flips if a key of UUIDs only, of any width, is held in another order than the one int the packed loop made of
    its parts gave (and so than the UUIDs' own order): the shape that makes one int a key without a loop over its
    parts must order exactly as the loop did, edges among the values (0, 2**128 - 1, small ints)."""
    kinds = ("uuid",) * width
    key = tuple(f"k{n}" for n in range(width))
    standing = Standing(table="t", key=key, key_types=kinds, held=("v",), member=lambda row: True)
    for size in (0, 1, 64, 4_097, 9_000):
        # the table and the order it is held against are made off the loop: setup, not a turn of the set's
        cold_rows, expected = await asyncio.to_thread(_uuid_table, key, size)
        rows = _held_from(standing, cold_rows)
        assert await rows.keys() == expected, f"{width} UUIDs at {size} rows"


def _found_standing(case: str) -> Standing:
    """a set found by two columns, in one of the shapes its lookups are gathered in: a found column inside the key and
    one outside it, UUIDs, signed integers and text."""
    shapes: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
        # key types, held columns, found-by columns, found-by types
        "two uuids, found by a key uuid and a held text": (("uuid", "uuid"), ("o",), ("k1", "o"), ("uuid", "text")),
        "bigint and uuid, found by a key bigint and a held bigint": (
            ("bigint", "uuid"),
            ("n",),
            ("k0", "n"),
            ("bigint", "bigint"),
        ),
        "text and integer, found by a key integer and a held uuid": (
            ("text", "integer"),
            ("u",),
            ("k1", "u"),
            ("integer", "uuid"),
        ),
        "one uuid, found by a held uuid and a held integer": (("uuid",), ("u", "i"), ("u", "i"), ("uuid", "integer")),
    }
    key_types, held, found_by, found_by_types = shapes[case]
    return Standing(
        table="t",
        key=tuple(f"k{n}" for n in range(len(key_types))),
        key_types=key_types,
        held=(*held, "keep"),
        member=lambda row: bool(row["keep"]),
        found_by=found_by,
        found_by_types=found_by_types,
    )


def _found_rows(standing: Standing, size: int, pick: random.Random) -> list[dict[str, Any]]:
    """up to ``size`` rows of ``standing``, each key read once: each found value drawn from a dozen values so many rows
    share one, each other key part drawn afresh (edges among them); a held found value NULL now and then, and a row in
    seven not standing."""
    pools = {
        column: [_value(kind, pick) for _ in range(12)]
        for column, kind in zip(standing.found_by, standing.found_by_types, strict=True)
    }
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for n in range(size):
        row: dict[str, Any] = {
            column: pick.choice(pools[column]) if column in pools else _value(kind, pick)
            for column, kind in zip(standing.key, standing.key_types, strict=True)
        }
        for column in standing.held:
            if column in pools:
                row[column] = None if pick.random() < 0.1 else pick.choice(pools[column])
        row["keep"] = n % 7 != 3
        rows.setdefault(standing.key_of(row), row)
    return list(rows.values())


async def _found_as_walked(rows: StandingRows, standing: Standing, values: Mapping[str, list[Any]]) -> None:
    """every found-by answer of ``rows`` for each of ``values`` equals a walk of what it holds, and each held row with
    a value is found by it once."""
    held = await rows.held()
    for column in standing.found_by:
        distinct = list(dict.fromkeys(values[column]))
        for value in distinct:
            assert await rows.found_by(column, value) == _walked(held, column, value), f"{column} = {value!r}"
        found = [key for value in distinct for key in await rows.found_by(column, value)]
        assert sorted(found) == sorted(key for key, row in held.items() if row[column] is not None), column


@pytest.mark.parametrize(
    "case",
    [
        "two uuids, found by a key uuid and a held text",
        "bigint and uuid, found by a key bigint and a held bigint",
        "text and integer, found by a key integer and a held uuid",
        "one uuid, found by a held uuid and a held integer",
    ],
)
async def test_the_lookups_gathered_in_the_cold_pass_answer_as_a_walk_of_the_held_rows(case: str) -> None:
    """Flips if a found-by lookup the cold read gathers in its own pass (each entry's sort key made from the key's own)
    answers any value otherwise than a walk of the held rows: a found column inside the key or outside it, UUIDs,
    negative integers and text, a NULL value, rows that do not stand; and with a key read twice (the last row held,
    its value the one found), at sizes either side of a build step."""
    standing = _found_standing(case)
    pick = random.Random(case)
    for size in (1, 64, 4_097, 9_000):
        cold_rows = _found_rows(standing, size, pick)
        values = {column: [row[column] for row in cold_rows if row[column] is not None] for column in standing.found_by}
        await _found_as_walked(_held_from(standing, cold_rows), standing, values)
        # a tenth of the keys read again later with other found values: the later row is the one held and found
        again = [
            dict(
                row, **{column: pick.choice(values[column]) for column in standing.found_by if column in standing.held}
            )
            for row in cold_rows[: size // 10 + 1]
        ]
        await _found_as_walked(_held_from(standing, cold_rows + again), standing, values)


async def test_a_found_value_of_another_type_is_refused_as_the_walk_refused_it() -> None:
    """Flips if the cold read refuses a found-by value of another type than declared otherwise than a walk of the held
    rows in key order did: the first such value in key order named (whatever order the rows were read in), and none
    refused that is not held (a row that does not stand, or one read again with a value of its type)."""
    customer, low, high = uuid4(), UUID(int=1), UUID(int=2)
    standing = _owned()

    def row(agent: UUID, owner: Any, *, deleted: bool = False) -> dict[str, Any]:  # noqa: ANN401
        return {"customer_id": customer, "id": agent, "is_deleted": deleted, "owner": owner}

    two_wrong = _held_from(standing, [row(high, 8), row(low, 7)])
    with pytest.raises(ValueError, match="found-by column 'owner' holds 7, not a str"):
        await two_wrong.count()
    read_again = _held_from(standing, [row(low, 7), row(high, "bob"), row(low, "ann")])
    assert await read_again.found_by("owner", "ann") == [(customer, low)]
    assert await read_again.found_by("owner", "bob") == [(customer, high)]
    not_standing = _held_from(standing, [row(low, 7, deleted=True), row(high, "bob")])
    assert await not_standing.found_by("owner", "bob") == [(customer, high)]
    assert await not_standing.found_by("id", low) == []


#: the held rows of the speed test below: about the hub's active agents (two UUIDs a key, found by id) at real size
_SPEED_ROWS = 17_143


# times against the host's quiet (best_seconds_interleaved): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
async def test_the_cold_build_with_a_found_by_lookup_costs_little_more_than_without() -> None:
    """Flips if the cold build of 17,143 rows keyed by two UUIDs, found by one of them, costs past 2.4 times the same
    build with no lookup declared (each best of 7, the two run turn about). The lookup was a second walk of the
    finished map, each entry's three UUIDs sorted by a loop over its parts.

    This test on the testament pool's exclusive loop_timing runner, five runs each, 2026-12-04: with the second walk
    2.7-2.9x (24.8-26.3 ms against 9.1-9.4 ms); with the lookup gathered in the cold pass and three UUIDs one
    expression, 1.8-2.1x (17.9-18.3 ms against 8.6-8.8 ms; one run 36.6 against 20.1). CPU on an Apple M4 at load 7,
    11 interleaved runs each: 3.65x best and 3.06x median before (67.6 ms against 18.5 ms best), 1.96x and 2.09x after
    (41.6 ms against 21.2 ms). What is left of the lookup is its entries (about 6 ms on the M4) and its own sorted
    build (about 10 ms), each as large as the held map's own, so the factor sits between the two."""
    pick = random.Random(_SPEED_ROWS)
    cold_rows = [
        {"customer_id": UUID(int=pick.getrandbits(128)), "id": UUID(int=pick.getrandbits(128)), "is_deleted": False}
        for _ in range(_SPEED_ROWS)
    ]
    found = Standing(
        table=_TABLE,
        key=("customer_id", "id"),
        key_types=("uuid", "uuid"),
        held=("is_deleted",),
        member=lambda row: not row["is_deleted"],
        found_by=("id",),
        found_by_types=("uuid",),
    )

    async def build(standing: Standing) -> None:
        assert await _held_from(standing, cold_rows).count() == _SPEED_ROWS

    baseline, took = await best_seconds_interleaved(lambda: build(_standing()), lambda: build(found), runs=7)
    print(f"cold build of {_SPEED_ROWS} rows: {took * 1000:.1f} ms found by id, {baseline * 1000:.1f} ms without")
    problem = budget_problem("the cold build with a found-by lookup", took, baseline, factor=2.4)
    assert problem is None, problem


#: the most tracked objects Python's cycle collector may walk in one turn of the cold build. A turn's own work is a
#: step (frozen_state.SORTED_MAP_STEP, 4,096 rows: about 3 tracked objects a row allocated, 12,345 at most measured),
#: and the young collections that allocation sets off walk only young objects: a first-generation collection at most
#: its threshold (2,000) and a second-generation one at most that and ten batches' survivors (~22,000). Measured on
#: this test (Python 3.14.9, testament pool and an Apple M4): a turn with no full collection walked at most 36,063 and
#: spent at most 7 ms. A full (oldest-generation) collection walks every tracked object outside the frozen heap, here
#: 263,000-351,000, so it grows with what the process holds, never with the step
_WALKED_A_TURN = 50_000


async def test_no_turn_of_the_cold_build_makes_the_collector_walk_more_than_a_step() -> None:
    """Flips if one turn of the event loop in the cold build has Python's cycle collector walk more tracked objects
    than a step's worth (counted, not timed), at the size and in the shape of
    test_the_cold_build_with_a_found_by_lookup_costs_little_more_than_without: 17,143 rows of two UUIDs, built without
    a lookup and found by id, turn about, seven times each.

    Why: that test failed the loop-stall guard on CI at 2309c3b84 (exclusive loop_timing runner, brooks-nas): 0.267 s
    of CPU in one turn against 0.25 s, held in ``StandingRows._load`` at ``values.append(dict(row))`` (line 717 there;
    the code is the same at this test's commit). That is the row pass, not the cold read (the test's answers a list
    already made) nor a step of ``sorted_map_steps``. Its turn judges one step of rows, 4,096, about 5-7 ms of CPU on an
    M4; the rest is a full collection set off by the step's allocations (each a dict copy, a key tuple and a found-by
    entry a row), which walks every tracked object the process holds outside its frozen heap. Measured here with a
    collector callback (Python 3.14.9, Apple M4): 867 turns, 310 collections, 2 of them full, each in a row-pass turn
    of 4,096 rows; those two turns took 95-150 ms of CPU, the full collection alone 90-134 ms over 263,000-318,000
    objects (the earlier builds' maps, which only it frees: 211,138 and 263,985 freed, so a dropped StandingRows sits
    in a reference cycle; and the cold rows); every other turn took at most 7 ms. On a runner 2x slower that turn is
    the 0.267 s. On the testament pool this test counts 869 turns, the busiest walking 351,014 objects.

    The bound is on the walk, not the time: the held rows are Python objects made on the loop, so a full collection
    lands in some turn of the build and walks everything held, whatever the step. The fix moves the build and the
    held rows off Python objects on the loop (the rule: no CPU work in the serving process; rows as Arrow), and this
    test then sees young collections only.

    Counted each turn: the rows judged, the tracked objects allocated (net, as the collector counts them), and the
    objects each collection in it walked (its generations' sizes as it starts). From a frozen heap with the collector's
    counts at zero, so the same objects are allocated and collected in the same turns run to run; the busiest turn's
    walk is a full collection's or not, whichever turn it lands in."""
    pick = random.Random(_SPEED_ROWS)
    judged = 0

    def stands(row: Mapping[str, Any]) -> bool:
        nonlocal judged
        judged += 1
        return not row["is_deleted"]

    plain = Standing(
        table=_TABLE, key=("customer_id", "id"), key_types=("uuid", "uuid"), held=("is_deleted",), member=stands
    )
    found = Standing(
        table=_TABLE,
        key=("customer_id", "id"),
        key_types=("uuid", "uuid"),
        held=("is_deleted",),
        member=stands,
        found_by=("id",),
        found_by_types=("uuid",),
    )
    # what came before the test is frozen out of the collector, and its counts start at zero (a collection of
    # nothing): the turns that collect, and what each walks, are this test's alone. The cold rows are made after, as
    # the speed test makes them, so a full collection walks them too
    gc.freeze()
    gc.collect()
    cold_rows = [
        {"customer_id": UUID(int=pick.getrandbits(128)), "id": UUID(int=pick.getrandbits(128)), "is_deleted": False}
        for _ in range(_SPEED_ROWS)
    ]
    walked = 0
    allocated = 0
    young = gc.get_count()[0]
    collections: list[int] = []

    def collecting(phase: str, info: dict[str, int]) -> None:
        nonlocal walked, allocated, young
        if phase == "start":
            generation = info["generation"]
            walked += sum(len(gc.get_objects(each)) for each in range(generation + 1))
            allocated += gc.get_count()[0] - young
            young = 0
            collections.append(generation)

    # (rows judged, tracked objects allocated, objects the collector walked, its collections' generations) a turn
    per_turn: list[tuple[int, int, int, tuple[int, ...]]] = []
    seen_rows = 0

    def close_turn() -> None:
        nonlocal seen_rows, walked, allocated, young
        count = gc.get_count()[0]
        per_turn.append((judged - seen_rows, allocated + count - young, walked, tuple(collections)))
        seen_rows, walked, allocated, young = judged, 0, 0, count
        collections.clear()

    # a turn is one callback the loop runs (a task's step), as the loop-stall guard counts it: each closed as it ends;
    # what the loop does between callbacks counts to the next
    gc.callbacks.append(collecting)
    try:
        with timed_handles(lambda _seconds, _handle: close_turn()):
            # the callback running now began before the wrap, so its end is never seen: the count starts at the next
            await asyncio.sleep(0)
            close_turn()
            per_turn.clear()
            for _ in range(7):
                for standing in (plain, found):
                    assert await _held_from(standing, cold_rows).count() == _SPEED_ROWS
    finally:
        gc.callbacks.remove(collecting)
    close_turn()
    most_rows = max(turn[0] for turn in per_turn)
    most_allocated = max(turn[1] for turn in per_turn)
    rows, allocs, most, generations = max(per_turn, key=lambda turn: turn[2])
    full = sum(1 for turn in per_turn if 2 in turn[3])
    young_most = max((turn[2] for turn in per_turn if 2 not in turn[3]), default=0)
    print(
        f"{len(per_turn)} turns: most rows judged {most_rows:,}, most allocated {most_allocated:,}, most walked "
        f"{most:,} (without a full collection {young_most:,}); full collections in {full} turns"
    )
    assert most_rows <= frozen_state.SORTED_MAP_STEP, f"a turn judged {most_rows:,} rows, past a step"
    assert most <= _WALKED_A_TURN, (
        f"the busiest turn of {len(per_turn)} had the collector walk {most:,} objects (bound {_WALKED_A_TURN:,}): "
        f"collections of generations {generations} in a turn that judged {rows:,} rows and allocated {allocs:,} "
        f"tracked objects; the most rows any turn judged was {most_rows:,}, the most allocated {most_allocated:,}, "
        f"the most walked by a turn with no full collection {young_most:,}; full collections in {full} turns"
    )
