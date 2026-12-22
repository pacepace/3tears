"""the keys in flight -- the L1 fence's and the write buffer's -- are immutable packed batches, never state a key.

Pace, 2026-11-23: ``L1Fence._keys`` (a mutable record a key in flight) and ``WriteBuffer._buf`` / ``_in_flight`` (a
dict and a set a pending write) were per-key Python objects and mutable shared state. Each is now immutable values its
owner replaces whole: the fence a count, its writes in flight as one packed batch and its recorded changes as eras;
the buffer a tuple of sorted runs, each its keys as one packed string. These tests pin the behaviour both kept (who
may cache, what a drain claims and in what order, the claim's version guard), the shape (no dict or set, nothing
changed in place), and the cost bounds (an era's copy, the buffer's runs logarithmic in its keys).

Races: every method of both runs on the loop with no await between reading its state and replacing it (the buffer's
under its lock), so no interleaving of two coroutines could reach a half-made change before or after; the tests below
drive the interleavings a flush and a save, or a read and a write, really take, and pass on the old code as well.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from typing import Any

import pytest

from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core import packed_keys
from threetears.core.collections.l1_fence import FENCE_ERA_CHANGES, L1Fence
from threetears.core.collections import flush
from threetears.core.collections.flush import WriteBuffer


def _state_types(owner: object, names: tuple[str, ...]) -> set[type]:
    return {type(getattr(owner, name)) for name in names}


class TestTheFence:
    def test_the_fence_holds_no_dict_or_set(self) -> None:
        """Flips if the fence keeps a record a key: its state is counts, one packed batch and a tuple of eras."""
        fence = L1Fence()
        tickets = [fence.begin((f"k{i}",), writing=i % 2 == 0) for i in range(100)]
        assert _state_types(fence, fence.__slots__) <= {int, str, tuple}
        for ticket in tickets:
            fence.end(ticket)

    def test_a_read_is_overtaken_by_a_write_of_its_key_only(self) -> None:
        fence = L1Fence()
        read = fence.begin(("a",), writing=False)
        other = fence.begin(("b",), writing=False)
        write = fence.begin(("a",), writing=True)
        assert not fence.still_newest(read)
        assert fence.still_newest(other)
        assert fence.still_newest(write)
        for ticket in (read, other, write):
            fence.end(ticket)

    def test_a_read_taken_while_a_write_is_in_flight_is_contended_until_none_is(self) -> None:
        fence = L1Fence()
        first = fence.begin(("a",), writing=True)
        second = fence.begin(("a",), writing=True)
        assert not fence.still_newest(first) and not fence.still_newest(second)
        fence.end(first)
        read = fence.begin(("a",), writing=False)
        assert not fence.still_newest(read)  # the second write is still in flight
        fence.end(read)
        fence.end(second)
        read = fence.begin(("a",), writing=False)
        assert fence.still_newest(read)
        fence.end(read)

    def test_an_eviction_batch_prefix_and_drop_reach_the_keys_they_name(self) -> None:
        fence = L1Fence()
        tickets = {key: fence.begin(key, writing=False) for key in (("s1", "g1"), ("s1", "g2"), ("s2", "g1"))}
        fence.changed_many(packed_keys.packed([packed_keys.key_text(("s1", "g2"))]), 1)
        assert [fence.still_newest(t) for t in tickets.values()] == [True, False, True]
        fence.changed_under(((0, "s2"),))
        assert [fence.still_newest(t) for t in tickets.values()] == [True, False, False]
        fence.changed_all()
        assert not any(fence.still_newest(t) for t in tickets.values())
        for ticket in tickets.values():
            fence.end(ticket)

    def test_a_change_before_a_ticket_does_not_reach_it(self) -> None:
        fence = L1Fence()
        holder = fence.begin(("x",), writing=False)
        fence.changed(("a",))
        read = fence.begin(("a",), writing=False)
        assert fence.still_newest(read)
        fence.end(read)
        fence.end(holder)

    def test_a_long_held_ticket_sees_a_change_many_eras_later_and_the_eras_go_with_it(self) -> None:
        """Flips if a change recorded in a later era is missed, or eras outlive the tickets that need them."""
        fence = L1Fence()
        held = fence.begin(("a",), writing=False)
        # evictions of many keys are recorded whatever is held (one of a key no ticket holds is only counted)
        for i in range(10 * FENCE_ERA_CHANGES):
            fence.changed_many(packed_keys.packed([packed_keys.key_text((f"other{i}",)), "x"]), 2)
        assert fence.still_newest(held)
        # an era's copy is bounded, so the changes run over eras
        assert list(fence.recorded) == [FENCE_ERA_CHANGES] * 10
        fence.changed(("a",))
        assert not fence.still_newest(held)
        fence.end(held)
        assert fence.recorded == (0,)

    def test_with_nothing_held_a_change_is_only_counted(self) -> None:
        fence = L1Fence()
        fence.changed(("a",))
        fence.changed_many(packed_keys.NO_KEYS, 33_786)
        assert fence.recorded == (0,)
        assert fence.begin_scan().seen == 33_787

    async def test_a_read_racing_a_write_on_the_loop_declines_to_cache(self) -> None:
        """Two coroutines: a read awaits between its ticket and its check while a write of the key begins and ends.
        Holds on the old code too: no await inside either fence call, so no interleaving reaches a half-made change."""
        fence = L1Fence()
        read_may_cache: list[bool] = []

        async def read() -> None:
            with fence.watching(("a",), writing=False) as ticket:
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                read_may_cache.append(fence.still_newest(ticket))

        async def write() -> None:
            await asyncio.sleep(0)
            with fence.watching(("a",), writing=True):
                await asyncio.sleep(0)

        await asyncio.gather(read(), write())
        assert read_may_cache == [False]
        assert not fence.watched and not fence.begin_scan().contended


def _write(i: int) -> dict[str, Any]:
    return {"id": i}


class TestTheWriteBuffer:
    async def test_the_buffer_holds_no_dict_or_set_and_replaces_its_runs_whole(self) -> None:
        """Flips if the buffer keeps a dict or set a key, or changes a run in place."""
        buffer = WriteBuffer()
        for i in range(50):
            await buffer.add("t", i, _write(i))
        before = buffer.held_runs()
        held = [(run.keys, run.states) for run in before]
        await buffer.add("t", 3, _write(99))
        await buffer.drain()
        assert [(run.keys, run.states) for run in before] == held
        state = {name: value for name, value in vars(buffer).items() if name != "_lock"}
        assert not any(isinstance(value, (dict, set)) for value in state.values())

    async def test_a_drain_claims_in_the_order_keys_entered_and_a_rewrite_keeps_its_place(self) -> None:
        buffer = WriteBuffer()
        for key in ("c", "a", "b"):
            await buffer.add("t", key, {"v": 1})
        await buffer.add("t", "c", {"v": 2})
        claimed = await buffer.drain()
        assert [(w.entity_id, w.data["v"]) for w in claimed] == [("c", 2), ("a", 1), ("b", 1)]
        assert await buffer.re_enqueue("t", "a", {"v": 3}, retries=1)
        await buffer.add("t", "d", {"v": 1})
        assert [(w.entity_id, w.data["v"]) for w in await buffer.drain()] == [("a", 3), ("d", 1)]

    async def test_a_write_landing_during_a_flush_survives_its_ack_and_its_retry(self) -> None:
        buffer = WriteBuffer()
        await buffer.add("t", 1, _write(1))
        await buffer.add("t", 2, _write(2))
        claimed = await buffer.drain()
        assert len(claimed) == 2 and await buffer.drain() == []
        await buffer.add("t", 1, {"id": 1, "newer": True})
        await buffer.ack("t", 1)
        assert not await buffer.re_enqueue("t", 1, _write(1), retries=1)
        await buffer.ack("t", 2)
        assert buffer.pending_count() == 1
        assert [w.data for w in await buffer.drain()] == [{"id": 1, "newer": True}]

    async def test_remove_drops_pending_and_claimed_writes(self) -> None:
        buffer = WriteBuffer()
        await buffer.add("t", 1, _write(1))
        await buffer.drain()
        await buffer.add("t", 2, _write(2))
        assert await buffer.remove("t", 1) and await buffer.remove("t", 2)
        assert not await buffer.remove("t", 3)
        assert buffer.pending_count() == 0 and await buffer.drain() == []
        await buffer.ack("t", 1)  # its claim went with it
        assert buffer.pending_count() == 0

    async def test_a_restarts_durable_rows_are_claimed_once_and_acked(self) -> None:
        l1 = SQLiteBackend(":memory:")
        first = WriteBuffer(l1)
        await first.add("t", "a", {"id": "a"})
        await first.add("t", "b", {"id": "b"})
        after = WriteBuffer(l1)
        claimed = await after.drain()
        assert sorted(w.entity_id for w in claimed) == ["a", "b"]
        assert await after.drain() == [] and after.pending_count() == 0
        assert await after.re_enqueue("t", "a", {"id": "a", "retry": 1}, retries=1)
        await after.ack("t", "b")
        assert after.pending_count() == 1
        assert [w.entity_id for w in await after.drain()] == ["a"]

    async def test_the_runs_stay_logarithmic_and_a_drain_leaves_one(self) -> None:
        """Flips if a change copies every key (one run rebuilt whole) or runs pile up a key each."""
        buffer = WriteBuffer()
        count = 5_000
        for i in range(count):
            await buffer.add("t", i, _write(i))
            assert len(buffer.run_sizes()) <= 2 * math.log2(i + 2) + 2
        assert buffer.pending_count() == count
        claimed = await buffer.drain()
        assert buffer.run_sizes() == (count,) and len(claimed) == count
        # a flush's batch is acked at once: acked a write at a time in one turn, each copied the run's states
        await buffer.ack_many(claimed)
        assert buffer.pending_count() == 0
        await buffer.drain()
        assert buffer.run_sizes() == ()

    async def test_a_batch_of_33786_acks_is_version_guarded_and_deletes_every_durable_row_between_turns(self) -> None:
        """Flips if acking a flush's batch at once marks a newer write gone, misses a durable row, or holds the loop
        in one turn (the loop-stall guard: acked a write at a time, each copied its run's states and deleted its L1 row
        in a transaction of its own, the whole batch in one turn)."""
        l1 = SQLiteBackend(":memory:")
        buffer = WriteBuffer(l1)
        count = 33_786

        async def fill() -> None:
            for i in range(count):
                await buffer.add("t", i, _write(i))
                if not i % 512:
                    await asyncio.sleep(0)

        await fill()
        claimed = await buffer.drain()
        await buffer.add("t", 7, {"id": 7, "newer": True})
        await buffer.ack_many([*claimed, claimed[0]])
        assert buffer.pending_count() == 1
        held = l1.execute_query("SELECT key FROM write_buffer")
        assert [row["key"] for row in held] == ["t:7"]
        assert [w.data for w in await buffer.drain()] == [{"id": 7, "newer": True}]

    async def test_a_drain_reads_its_durable_rows_on_a_thread_and_claims_them_a_slice_a_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if a drain reads its durable rows on the loop's thread, or claims them all in one turn of the loop:
        33,786 rows' read and their bisections (``packed_keys.find_sorted``) held it 0.30-0.46 s, past the loop-stall
        guard's limit (brooks-5950x and brooks-nas, 2026-11-25)."""
        loop_thread = threading.get_ident()
        reads: list[int] = []

        class _Recording(SQLiteBackend):
            def execute_query(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
                if "write_buffer" in sql:
                    reads.append(threading.get_ident())
                return super().execute_query(sql, params)

        buffer = WriteBuffer(_Recording(":memory:"))
        # the buffer's own names, looked up as names: the slice a turn and the run whose bisection is watched
        private = ("_CLAIMED_PER_TURN", "_Run")
        per_turn, run_class = (getattr(flush, name) for name in private)
        count = 4 * per_turn
        for i in range(count):
            await buffer.add("t", i, _write(i))
            if not i % 128:
                # setup: each add's L1 upsert runs on the loop, 2,048 back to back held it 0.36 s on the pool
                await asyncio.sleep(0)
        ticks = 0
        stop = False
        # the ticker's count at each claimed row's bisection: the same count throughout means one turn
        at_find: list[int] = []
        find = run_class.find

        def recorded(run: Any, text: str) -> int:
            at_find.append(ticks)
            return int(find(run, text))

        async def ticker() -> None:
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0)

        monkeypatch.setattr(run_class, "find", recorded)
        task = asyncio.create_task(ticker())
        try:
            claimed = await buffer.drain()
        finally:
            stop = True
            await task
        assert len(claimed) == count
        assert reads and loop_thread not in reads, "the durable rows were read on the loop's thread"
        assert len(at_find) == count
        assert len(set(at_find)) >= 4, "every row was claimed in one turn of the loop"

    async def test_a_flush_and_saves_racing_on_the_loop_lose_no_newer_write(self) -> None:
        """Two coroutines: a flush drains and acks write by write, yielding between, while saves rewrite the same keys.
        Every newer write is still buffered after the flush. Holds on the old code too: each method runs under the
        buffer's lock with no await inside, so no interleaving reaches a half-made change."""
        buffer = WriteBuffer()
        for i in range(200):
            await buffer.add("t", i, {"id": i, "v": 0})

        async def flush() -> None:
            for write in await buffer.drain():
                await asyncio.sleep(0)
                await buffer.ack(write.table_name, write.entity_id)

        async def saves() -> None:
            for i in range(0, 200, 3):
                await asyncio.sleep(0)
                await buffer.add("t", i, {"id": i, "v": 1})

        await asyncio.gather(flush(), saves())
        left = await buffer.drain()
        assert left and all(write.data["v"] == 1 for write in left)
        assert buffer.pending_count() == len(left)


@pytest.mark.parametrize("count", [33_786])
def test_a_bulk_eviction_is_one_change_and_one_search_a_check(count: int) -> None:
    """At a commit's real size (33,786 keys, the WD2 bench): the eviction is one recorded change holding one batch, and a
    held ticket's check is one search of it."""
    fence = L1Fence()
    held = [fence.begin((f"S{i:02d}", f"{i:07d}"), writing=False) for i in range(100)]
    keys = [packed_keys.key_text((f"S{i % 50:02d}", f"{i:07d}")) for i in range(count)]
    fence.changed_many(packed_keys.packed(keys), count)
    assert fence.recorded == (1,)
    # the held keys the eviction names: (S<i>, i) for i < 50, where i % 50 == i
    assert [not fence.still_newest(ticket) for ticket in held] == [i < 50 for i in range(100)]
    for ticket in held:
        fence.end(ticket)


@pytest.mark.loop_timing
def test_a_held_reads_check_after_1000_writes_of_other_keys_is_within_budget() -> None:
    """Speed budget (Pace, 2026-11-23: a fence check runs on every cached read). 1,000 reads held while 1,000 writes of
    other keys begin and end: nothing is recorded, and each held read's check costs at most 2 us. Recording every
    write made each check walk them: 10 us (the record a key it replaced: 0.03 us; now 0.2 us)."""
    fence = L1Fence()
    held = [fence.begin(("r", f"{i:07d}"), writing=False) for i in range(1_000)]
    for i in range(1_000):
        write = fence.begin(("w", f"{i:07d}"), writing=True)
        fence.end(write)
    assert fence.recorded == (0,)
    best = math.inf
    for _ in range(5):
        started = time.perf_counter()
        for ticket in held:
            assert fence.still_newest(ticket)
        best = min(best, (time.perf_counter() - started) / len(held))
    assert best < 2e-6, f"a check cost {best * 1e6:.2f} us"
    for ticket in held:
        fence.end(ticket)
