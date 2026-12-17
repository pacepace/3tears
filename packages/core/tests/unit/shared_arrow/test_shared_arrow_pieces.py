"""A result slot that grows piece by piece, every piece checked against the store's room, and published once.

The contracts (reports #53, ``SPEC-from-reports53-slot.md``): (a) a store with less room than a piece, but room for
the change, applies the change; (b) a result several pieces big is written in pieces and published as one version, a
lease on the old version still seeing the old rows, no piece left open once it is claimed; (c) a store with no room
for the next piece fails the whole result loudly -- refused counted, every piece discarded, nothing published -- and
a later result that fits applies. A part bigger than one piece is the only hard failure, named with its bytes;
(d) a slot that may grow (``grow_to``) is reserved at what its job expects, and a part bigger than its piece grows the
piece in place, the store's room checked again, failing only past ``grow_to`` or the room.
"""

from __future__ import annotations

import asyncio
import gc
import multiprocessing.connection
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import (
    MappedSegment,
    Parts,
    PiecedSlot,
    ResultFileTooBigError,
    SegmentSlot,
    SharedArrowFullError,
    SharedArrowPool,
    SharedArrowStore,
    in_pieces,
    read_version,
)
from threetears.core.testing.loop_lateness import turn_holds

TABLE = "t"

#: rows of one part: about 0.75 MB of Arrow
PART_ROWS = 50_000


def _part(value: int, rows: int = PART_ROWS) -> pa.Table:
    """one part's rows: ``a`` is ``value`` in every row, a short text beside it.

    :return: the part
    :rtype: pa.Table
    """
    return jobs.part_rows(value, rows)


async def _until(condition: Callable[[], bool], what: str, seconds: float = 30.0) -> None:
    """wait until ``condition()`` holds.

    :return: nothing
    :rtype: None
    """
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"never: {what}")
        await asyncio.sleep(0.01)


def _published_parts(segment: MappedSegment) -> Parts:
    """the claimed result's parts of :data:`TABLE`, linked as they are (no row copied).

    :return: the parts
    :rtype: Parts
    """
    prefix = f"{TABLE}@"
    parts = {
        name[len(prefix) :]: path for name, path in segment.files.items() if name.startswith(prefix) and name != prefix
    }
    return Parts(schema=segment.tables[TABLE].schema, parts=parts)


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[tuple[SharedArrowStore, SharedArrowPool]]:
    """a 24 MiB store and one worker over it.

    :return: the store and the pool
    :rtype: tuple[SharedArrowStore, SharedArrowPool]
    """
    store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
    made = SharedArrowPool(store, workers=1, private_bytes=1 << 40, name="pieces")
    yield store, made
    await made.close()


class TestASmallStore:
    def test_a_small_change_applies_where_a_whole_piece_has_no_room(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=12 << 20)
        store.publish("v1", {TABLE: Parts(schema=_part(0).schema, parts={"p0": _part(0, rows=400_000)})})
        # a whole piece (64 MiB) has no room in a 12 MiB store holding ~5.6 MB: one fixed slot would be refused
        with pytest.raises(SharedArrowFullError):
            store.reserve(64 << 20)
        refused = store.refused
        slot = store.reserve_pieces(64 << 20, minimum=1 << 20)
        with slot.writing() as write:
            write({TABLE: Parts(schema=_part(1).schema, parts={"p1": _part(1, rows=10)})})
        segment = store.claim(slot)
        assert segment is not None
        try:
            store.publish("v2", {TABLE: _published_parts(segment)}, base="v1")
        finally:
            segment.close()
        assert store.refused == refused
        with store.lease("v2") as version:
            assert set(version.tables) == {TABLE}
        assert store.status()["slots_open"] == 0
        assert store.status()["pieces_open"] == 0

    def test_a_store_without_the_minimum_refuses_the_first_piece(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=4 << 20)
        with pytest.raises(SharedArrowFullError):
            store.reserve_pieces(64 << 20, minimum=8 << 20)
        assert store.refused == 1
        assert store.status()["slots_open"] == 0


class TestABigResult:
    async def test_a_result_three_pieces_big_is_published_as_one_version(
        self, pool: tuple[SharedArrowStore, SharedArrowPool]
    ) -> None:
        store, workers = pool
        store.publish("v1", {TABLE: Parts(schema=_part(0).schema, parts={"p0": _part(0, rows=10)})})
        old = store.lease("v1")
        try:
            # 8 parts of ~0.75 MB in 2 MiB pieces: 3 pieces at least, in a worker process
            done = await workers.run(jobs.write_parts, TABLE, 8, PART_ROWS, read=False, result_pieces=2 << 20)
            assert done.value == 8
            segment = done.segment
            assert segment is not None
            assert store.status()["slots_open"] == 0
            assert store.status()["pieces_open"] == 0
            assert store.status()["pieces_used"] >= 3
            try:
                store.publish("v2", {TABLE: _published_parts(segment)}, base="v1")
            finally:
                segment.close()
            with read_version(store.root, "v2") as new:
                assert new.tables[TABLE].num_rows == 10 + 8 * PART_ROWS
            with read_version(store.root, "v1") as kept:
                assert kept.tables[TABLE].num_rows == 10
        finally:
            old.release()

    def test_steps_of_whole_tables_fill_pieces_in_turn(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        slot = store.reserve_pieces(2 << 20, minimum=1 << 20)
        with slot.writing() as write:
            for value in range(5):
                write({f"w{value}": _part(value)})
        segment = store.claim(slot)
        assert segment is not None
        try:
            assert sorted(segment.tables) == [f"w{value}" for value in range(5)]
            assert all(segment.tables[f"w{value}"].num_rows == PART_ROWS for value in range(5))
        finally:
            segment.close()
        assert store.status()["pieces_used"] >= 3
        assert store.segments() == ()

    def test_a_part_bigger_than_one_piece_fails_naming_it(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        slot = store.reserve_pieces(1 << 20, minimum=1 << 20)
        with pytest.raises(ResultFileTooBigError, match=r"part 'huge'.* bytes") as refused:
            with slot.writing() as write:
                write(
                    {
                        TABLE: Parts(
                            schema=_part(0).schema,
                            parts={"small": _part(0, rows=10), "huge": _part(1, rows=4 * PART_ROWS)},
                        )
                    }
                )
        assert refused.value.bound == 1 << 20
        assert refused.value.needs > refused.value.bound
        store.discard(slot)
        assert store.segments() == ()
        assert store.status()["slots_open"] == 0


class TestAPieceThatGrows:
    def test_a_part_bigger_than_its_piece_grows_it(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        slot = store.reserve_pieces(1 << 20, minimum=1 << 20, grow_to=8 << 20)
        huge = _part(1, rows=4 * PART_ROWS)
        assert huge.nbytes > 1 << 20
        with slot.writing() as write:
            write({TABLE: Parts(schema=_part(0).schema, parts={"small": _part(0, rows=10), "huge": huge})})
        segment = store.claim(slot)
        assert segment is not None
        try:
            assert segment.tables[TABLE].num_rows == 10 + 4 * PART_ROWS
        finally:
            segment.close()
        assert store.status()["pieces_grown"] >= 1
        assert store.refused == 0
        assert store.status()["slots_open"] == 0

    def test_a_part_past_grow_to_fails_naming_it(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        slot = store.reserve_pieces(1 << 20, minimum=1 << 20, grow_to=2 << 20)
        with pytest.raises(ResultFileTooBigError, match=r"part 'huge'.* bytes") as refused:
            with slot.writing() as write:
                write({TABLE: Parts(schema=_part(0).schema, parts={"huge": _part(1, rows=4 * PART_ROWS)})})
        assert refused.value.bound == 2 << 20
        assert refused.value.needs > refused.value.bound
        store.discard(slot)
        assert store.segments() == ()
        assert store.status()["pieces_grown"] == 0

    def test_no_room_to_grow_fails_counted(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=12 << 20)
        store.publish("v1", {TABLE: Parts(schema=_part(0).schema, parts={"p0": _part(0, rows=400_000)})})
        refused = store.refused
        # ~5.6 MB held of 12 MiB: a part of ~9 MB passes the room there is, however far the piece may grow
        slot = store.reserve_pieces(1 << 20, minimum=1 << 20, grow_to=64 << 20)
        with pytest.raises(SharedArrowFullError, match="no room to grow") as full:
            with slot.writing() as write:
                write({TABLE: Parts(schema=_part(0).schema, parts={"huge": _part(1, rows=12 * PART_ROWS)})})
        assert not isinstance(full.value, ResultFileTooBigError)
        store.discard(slot)
        assert store.refused == refused + 1
        assert store.segments() == ()
        assert store.status()["slots_open"] == 0

    def test_no_room_for_the_next_piece_names_the_bytes_needed_and_what_the_result_wrote_before(
        self, tmp_path: Path
    ) -> None:
        """Flips if a result refused its next piece says only the store's answer: the refusal names the file's bytes
        and the bytes the result's files held before it (reports, 2026-12-14: a refused cut must say what it needed,
        never only the store's size)."""
        store = SharedArrowStore(tmp_path / "shm", max_bytes=12 << 20)
        store.publish("v1", {TABLE: Parts(schema=_part(0).schema, parts={"p0": _part(0, rows=400_000)})})
        refused = store.refused
        # ~5.6 MB held of 12 MiB, and twelve parts of ~0.75 MB in pieces of 2 MiB: a piece finds no room part way
        slot = store.reserve_pieces(2 << 20, minimum=2 << 20)
        parts = {f"p{at}": _part(at) for at in range(12)}
        with pytest.raises(SharedArrowFullError, match=r"needs \d+ bytes past the \d+ the result wrote") as full:
            with slot.writing() as write:
                write({TABLE: Parts(schema=_part(0).schema, parts=parts)})
        store.discard(slot)
        said = re.search(r"needs (\d+) bytes past the (\d+) ", str(full.value))
        assert said is not None
        needs, before = int(said.group(1)), int(said.group(2))
        one_part = parts["p0"].nbytes // 2
        assert needs > one_part
        assert before > 2 * one_part
        assert store.refused == refused + 1
        assert store.status()["slots_open"] == 0

    def test_workers_asking_at_once_while_the_server_answers_one_are_queued_never_refused(self, tmp_path: Path) -> None:
        """Flips if workers asking the piece server at the same moment, while it answers another, are refused a
        connection (reports, 2026-12-14: two process workers writing pieced results at once found the socket's queue
        of one full, and macOS refused the connect: ``ConnectionRefusedError``, the cut's file failed). Every ask is
        queued and answered once the server is free."""
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        slot = store.reserve_pieces(1 << 20, minimum=1 << 20)
        asking = 16
        begun = threading.Barrier(asking + 1)
        answers: list[dict[str, Any]] = []
        failed: list[BaseException] = []

        def ask() -> None:
            begun.wait()
            try:
                with multiprocessing.connection.Client(slot.address, family="AF_UNIX", authkey=slot.authkey) as asked:
                    # a growth of a slot nobody holds: answered "refused" by the store, once it is free
                    asked.send({"slot": "s-none", "piece": 0, "grow": 1})
                    answers.append(asked.recv())
            except OSError as error:
                failed.append(error)

        threads = [threading.Thread(target=ask) for _ in range(asking)]
        # one asker connects and says nothing yet: the server takes that connection and waits on it, as it does
        # through a long answer, and the rest connect meanwhile
        with multiprocessing.connection.Client(slot.address, family="AF_UNIX", authkey=slot.authkey) as slow:
            for thread in threads:
                thread.start()
            begun.wait()
            # let every connect land while the server is busy (a refused one fails at once; a queued one waits)
            threading.Event().wait(0.5)
            slow.send({"slot": "s-none", "piece": 0, "grow": 1})
            assert "refused" in slow.recv()
        for thread in threads:
            thread.join(timeout=30)
        assert failed == []
        assert len(answers) == asking
        assert all("refused" in answer for answer in answers)
        store.discard(slot)

    def test_grow_to_under_the_piece_is_refused(self, tmp_path: Path) -> None:
        store = SharedArrowStore(tmp_path / "shm", max_bytes=24 << 20)
        with pytest.raises(ValueError, match="grow_to"):
            store.reserve_pieces(2 << 20, minimum=1 << 20, grow_to=1 << 20)


class TestAFullStore:
    async def test_no_room_for_the_next_piece_fails_the_whole_result_and_a_later_one_applies(
        self, pool: tuple[SharedArrowStore, SharedArrowPool]
    ) -> None:
        store, workers = pool
        store.publish("v1", {TABLE: Parts(schema=_part(0).schema, parts={"p0": _part(0, rows=400_000)})})
        refused = store.refused
        # ~5.6 MB held of 24 MiB, and a result of ~30 MB in pieces of 6 MiB, each at least 4 MiB: a piece finds no room
        with pytest.raises(SharedArrowFullError):
            await workers.run(
                jobs.write_parts, TABLE, 40, PART_ROWS, read=False, result_pieces=6 << 20, result_minimum=4 << 20
            )
        assert store.refused == refused + 1
        await _until(lambda: store.status()["slots_open"] == 0, "every piece discarded")
        await _until(lambda: store.segments() == (), "every piece's files gone")
        assert store.current is not None and store.current.name == "v1"
        assert store.versions() == ("v1",)
        done = await workers.run(
            jobs.write_parts, TABLE, 2, PART_ROWS, read=False, result_pieces=6 << 20, result_minimum=4 << 20
        )
        assert done.segment is not None
        try:
            store.publish("v2", {TABLE: _published_parts(done.segment)}, base="v1")
        finally:
            done.segment.close()
        assert store.current is not None and store.current.name == "v2"


#: a store whose piece server's answer held it last: freed on the server's own thread as the answer ends
_FREED_ON_THE_SERVERS_THREAD = textwrap.dedent(
    """
    import gc, multiprocessing.connection, threading
    from threetears.core.shared_arrow import _PieceServer
    gc.disable()
    answering, go = threading.Event(), threading.Event()

    class Store:
        def answer(self, request):
            answering.set()
            go.wait()
            return {"piece": 1}

    store = Store()
    server = _PieceServer(store, store.answer)
    client = multiprocessing.connection.Client(server.address, family="AF_UNIX", authkey=server.authkey)
    client.send({})
    answering.wait(10)
    del store
    go.set()
    print(client.recv() if client.poll(10) else "no answer", flush=True)
    client.close()
    server._thread.join(20)
    print("stopped" if not server.serving else "hung", flush=True)
    """
)


class TestAStoreFreedOnItsServersThread:
    def test_the_server_answers_and_stops(self) -> None:
        # the store's finalizer wakes its server with a connection, whose handshake the server answers: run on the
        # server's own thread (its answer held the store last) it waited for its own answer for ever (2026-11-16)
        child = subprocess.run(
            [sys.executable, "-c", _FREED_ON_THE_SERVERS_THREAD],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert child.returncode == 0, child.stderr
        assert child.stdout.splitlines() == ["{'piece': 1}", "stopped"], child.stdout + child.stderr


class TestAStoreFreedOnALoop:
    async def test_its_finalizer_wakes_its_server_off_the_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if the store's finalizer wakes its piece server on the thread that freed the store: freed by a
        collection on a serving loop, the wake's connect and handshake ran there and held the loop 0.268 s
        (2026-11-29). Freed here on a running loop, the wake's connect comes from another thread, and the server
        still stops."""
        loop_thread = threading.current_thread()
        real = multiprocessing.connection.Client
        connected_on: list[threading.Thread] = []
        woke = threading.Event()

        def client(*args: Any, **kwargs: Any) -> Any:
            connected_on.append(threading.current_thread())
            if threading.current_thread() is loop_thread:
                # never the socket on the loop: say so, and do no IO here
                woke.set()
                raise OSError("a socket opened on the event loop's thread")
            try:
                return real(*args, **kwargs)
            finally:
                woke.set()

        monkeypatch.setattr(multiprocessing.connection, "Client", client)
        before = set(_piece_servers())
        store = SharedArrowStore(tmp_path / "shm", max_bytes=64 << 20)
        # a slot in pieces starts the store's piece server
        store.reserve_pieces(2 << 20, minimum=1 << 20)
        (server,) = set(_piece_servers()) - before
        freed = weakref.ref(store)
        del store
        gc.collect()
        assert freed() is None
        assert await asyncio.to_thread(woke.wait, 10)
        assert connected_on and all(thread is not loop_thread for thread in connected_on), connected_on
        await asyncio.to_thread(server.join, 10)
        assert not server.is_alive()


def _served_store(root: Path) -> tuple[SharedArrowStore, threading.Thread, str]:
    """a store with its piece server started (a slot in pieces starts it), the server's thread and its socket. The
    store is held in no cycle, so ``del`` of the last reference frees it (and runs its server's finalizer) at once on
    the thread that drops it.

    :return: the store, its piece server's thread and the server's socket
    :rtype: tuple[SharedArrowStore, threading.Thread, str]
    """
    before = set(_piece_servers())
    store = SharedArrowStore(root, max_bytes=64 << 20)
    slot = store.reserve_pieces(2 << 20, minimum=1 << 20)
    (server,) = set(_piece_servers()) - before
    return store, server, slot.address


#: how long a gone store's server may take to stop once its finalizer ran: the stopper's connect and the server's
#: next accept, milliseconds on any host
_STOPS_WITHIN_SECONDS = 10.0


def _stops(server: threading.Thread, address: str) -> bool:
    """whether the piece server on thread ``server`` stopped within the bound and its socket ``address`` is gone."""
    deadline = time.monotonic() + _STOPS_WITHIN_SECONDS
    while server.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    return not server.is_alive() and not os.path.exists(address)


class TestAStoresFinalizerNeverBlocks:
    def test_it_starts_no_thread_and_the_server_still_stops(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if the finalizer starts a thread: ``Thread.start`` waits for the new thread to run, and on a
        serving loop that wait held a turn 0.15-0.72 s (reports' change-cost test, 2026-11-29). Started here, a
        thread start would be counted (and refused); none is, and the stopper started with the server stops it."""
        store, server, address = _served_store(tmp_path / "shm")
        started: list[str] = []

        def start(thread: threading.Thread) -> None:
            started.append(thread.name)
            raise RuntimeError("a thread started by a store's finalizer")

        monkeypatch.setattr(threading.Thread, "start", start)
        del store
        monkeypatch.undo()
        assert started == []
        assert _stops(server, address)

    def test_many_stores_gone_at_once_all_stop_on_one_stopper(self, tmp_path: Path) -> None:
        served = [_served_store(tmp_path / f"shm{at}") for at in range(32)]
        stores = [store for store, _, _ in served]
        servers = [(server, address) for _, server, address in served]
        del served, stores
        assert all(_stops(server, address) for server, address in servers)
        stoppers = [thread for thread in threading.enumerate() if thread.name == "shared-arrow-pieces-stop"]
        assert len(stoppers) == 1, stoppers


#: the longest one turn may hold the loop while a store is dropped on it: the finalizer's put, microseconds; a thread
#: started there waited 0.15-0.72 s for it to run (2026-11-29)
_DROP_TURN_MAX_SECONDS = 0.05


# bounds its own time on the host (turn_holds): run apart, never beside other work (tests/timing_suite.py)
@pytest.mark.loop_timing
class TestAStoreDroppedOnALoopHoldsNoTurn:
    async def test_the_drop_holds_no_turn_long_and_the_server_stops(self, tmp_path: Path) -> None:
        store, server, address = await asyncio.to_thread(_served_store, tmp_path / "shm")
        dropped = asyncio.Event()

        def drop() -> None:
            nonlocal store
            del store
            dropped.set()

        with turn_holds() as holds:
            asyncio.get_running_loop().call_soon(drop)
            await dropped.wait()
        longest = max(seconds for seconds, _ in holds)
        assert longest < _DROP_TURN_MAX_SECONDS, f"a turn held the loop {longest * 1000:.1f} ms as a store was dropped"
        assert await asyncio.to_thread(_stops, server, address)


#: a forked child's first piece server: the stopper it inherited has no thread there, so the child starts its own
_FORKED_CHILD_STOPS_ITS_SERVER = textwrap.dedent(
    """
    import os, sys
    from threetears.core.shared_arrow import _PieceServer

    class Store:
        def answer(self, request):
            return {"piece": 1}

    parent_store = Store()
    parent_server = _PieceServer(parent_store, parent_store.answer)
    pid = os.fork()
    if pid == 0:
        store = Store()
        server = _PieceServer(store, store.answer)
        del store
        server._thread.join(10)
        os._exit(0 if not server.serving and not os.path.exists(server.address) else 3)
    _, status = os.waitpid(pid, 0)
    print("child stopped" if os.waitstatus_to_exitcode(status) == 0 else "child hung", flush=True)
    del parent_store
    parent_server._thread.join(10)
    print("stopped" if not parent_server.serving else "hung", flush=True)
    """
)


class TestAForkedChild:
    def test_its_store_gone_stops_its_server(self) -> None:
        child = subprocess.run(
            [sys.executable, "-c", _FORKED_CHILD_STOPS_ITS_SERVER],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert child.returncode == 0, child.stderr
        assert child.stdout.splitlines() == ["child stopped", "stopped"], child.stdout + child.stderr


def _piece_servers() -> list[threading.Thread]:
    """the piece servers' threads running in this process."""
    return [thread for thread in threading.enumerate() if thread.name == "shared-arrow-pieces"]


def test_a_table_past_a_piece_is_given_in_parts_each_within_it_and_the_same_rows_in_order() -> None:
    """Flips if a result table past its slot's piece is given whole (it then fails the job: dev replay 17's
    17,314,809-byte cut against a 16 MiB piece), if a part passes the piece once its framing's share is left (an even
    cut by bytes whose wide rows bunch together is cut again), if the parts are not the table's rows in its order, or
    if a table that fits, or a slot that is one segment, is cut at all. Pure: no store, no worker."""
    narrow = pa.table({"k": pa.array(["n"] * 3_000), "v": pa.array(range(3_000), pa.int64())})
    wide = pa.table({"k": pa.array(["w" * 400] * 1_000), "v": pa.array(range(3_000, 4_000), pa.int64())})
    # the wide rows bunched at the end: an even cut by the table's bytes leaves its last slice past the budget
    rows = pa.concat_tables([narrow, wide]).combine_chunks()
    piece = 64 << 10
    slot = PiecedSlot(root="", slot_id="s", piece_bytes=piece, first_bytes=piece, address="", authkey=b"")
    given = in_pieces(rows, slot)
    assert isinstance(given, Parts) and given.schema.equals(rows.schema)
    names = list(given.parts)
    assert names == sorted(names) and len(names) > rows.nbytes // piece, "file-name order is row order, every part"
    assert all(part.nbytes <= piece - piece // 8 for part in given.parts.values()), "each part within its share"
    assert pa.concat_tables(given.parts.values()).equals(rows), "the parts are the table's rows, in order"
    small = rows.slice(0, 100)
    assert in_pieces(small, slot) is small, "a table that fits is given whole"
    assert in_pieces(rows, SegmentSlot(root="", slot_id="s", max_bytes=piece)) is rows, "a segment is bound whole"
