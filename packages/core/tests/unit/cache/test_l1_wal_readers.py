"""Readers of the L1 never wait out a writer (SQ1 audit item 5, bench_opts.py, as tests).

The L1 was a memdb database, whose lock covers the whole database: a reader that met a writer on another thread slept
in SQLite's busy handler, 11-36 ms an overlap, and a writer that never paused starved readers for seconds (2,552 ms
p50 on Linux tmpfs, 5,202 ms on macOS; bench_opts_linux.log, bench_opts.log). The L1 is now a WAL file: a reader reads
the last commit while one writer writes.

The property is about a lock, so it is asserted on the lock, not on a clock. A writer that never pauses is, at every
instant a reader can meet it, a writer holding the write lock in an open transaction; the test holds a writer exactly
there, for as long as the reader reads, and gives the reader no busy handler at all (``busy_timeout=0``): a read that
would have waited on the writer fails with ``SQLITE_BUSY`` instead of sleeping. A probe proves the writer held the
lock before and after the reads. Nothing is timed, so a loaded host or a preempted thread cannot fail it; it once
bounded each read at 15 ms of wall clock, which a scheduler preemption on a shared runner crossed (#1374).
"""

from __future__ import annotations

import select
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import Column, MetaData, String, Table

from threetears.core.cache.l1_lru import L1Ledger
from threetears.core.cache.sqlite import SQLiteBackend
from threetears.core.testing.l1_tables import L1_EVICTION_INFO, TEST_L1_TABLE

_ROWS = 10_000
_PAD = "x" * 400
#: transactions the writer holds open in turn, each committed before the next begins
_ROUNDS = 3
#: point reads made while each one is held
_READS_A_ROUND = 500
#: a hang guard on each reply from the writer process, never a bound on how fast anything is
_REPLY_SECONDS = 120.0
#: a write may cost this much more on the file than on memdb: measured 0.4-1.3x on tmpfs, 1.2-1.9x on macOS APFS
_WRITE_RATIO_MAX = 2.5


def _backend(directory: Path) -> SQLiteBackend:
    metadata = MetaData()
    Table(
        "wal_rows",
        metadata,
        Column("id", String, primary_key=True),
        Column("member_id", String),
        Column("body", String),
        info={L1_EVICTION_INFO: TEST_L1_TABLE},
    )
    backend = SQLiteBackend(
        db_name=f"wal_{uuid.uuid4().hex[:8]}", directory=directory, budget=L1Ledger(1 << 34, thread=False)
    )
    backend.initialize(metadata)
    backend.upsert_many("wal_rows", [{"id": f"k{i:08d}", "member_id": "p", "body": _PAD} for i in range(_ROWS)])
    return backend


def _rewrite(conn: object, deletes: list[tuple[str]], rows: list[tuple[str, str, str]]) -> None:
    """one writer's transaction: delete and re-insert the keys, as an eviction then a pull-through do; the same
    statements on any connection, so the storage is the only difference."""
    conn.execute("BEGIN IMMEDIATE")  # type: ignore[attr-defined]
    conn.executemany("DELETE FROM wal_rows WHERE id = ?", deletes)  # type: ignore[attr-defined]
    conn.executemany("INSERT INTO wal_rows VALUES (?,?,?)", rows)  # type: ignore[attr-defined]
    conn.execute("COMMIT")  # type: ignore[attr-defined]


#: the writer: another process on the same file (WAL works across processes), so the reader's process holds no lock
#: of its own that could stand in for SQLite's. Each ``next`` on stdin commits what it holds (nothing, the first time),
#: begins the next transaction, rewrites every key as an eviction then a pull-through do, and answers with the tag it
#: wrote while that transaction is still open: it holds the write lock until the following command.
_WRITER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA busy_timeout=5000")
conn.execute("PRAGMA synchronous=OFF")
keys = [f"k{i:08d}" for i in range(int(sys.argv[2]))]
deletes = [(key,) for key in keys]
held = 0
for line in sys.stdin:
    if held:
        conn.execute("COMMIT")
    if line.strip() == "stop":
        print("stopped", flush=True)
        break
    held += 1
    conn.execute("BEGIN IMMEDIATE")
    conn.executemany("DELETE FROM wal_rows WHERE id = ?", deletes)
    conn.executemany("INSERT INTO wal_rows VALUES (?,?,?)", [(key, f"w{held}", "x" * 400) for key in keys])
    print(f"holding w{held}", flush=True)
"""


def _reply(writer: subprocess.Popen[str]) -> str:
    """the writer's answer to the last command; the deadline only turns a wedged writer into a failure, not a hang."""
    assert writer.stdout is not None
    # poll, not select: select refuses a descriptor past 1023, which a test process with many files open hands out
    poller = select.poll()
    poller.register(writer.stdout, select.POLLIN)
    ready = poller.poll(_REPLY_SECONDS * 1000)
    assert ready, f"the writer gave no reply in {_REPLY_SECONDS:.0f} s"
    return writer.stdout.readline().strip()


def _command(writer: subprocess.Popen[str], command: str) -> str:
    assert writer.stdin is not None
    writer.stdin.write(f"{command}\n")
    writer.stdin.flush()
    return _reply(writer)


def _writer_holds_the_lock(path: Path) -> bool:
    """whether another connection, asking for the write lock without waiting, is refused it: the writer holds it."""
    probe = sqlite3.connect(str(path), isolation_level=None)
    try:
        probe.execute("PRAGMA busy_timeout=0")
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            return True
        probe.execute("ROLLBACK")
        return False
    finally:
        probe.close()


class TestAReaderNeverWaitsOutAWriter:
    @pytest.mark.parametrize("reader", ["statement", "backend"])
    def test_point_reads_never_wait_on_a_writer_that_never_pauses(self, tmp_path: Path, reader: str) -> None:
        backend = _backend(tmp_path)
        path = backend.file_path
        assert path is not None
        keys = [f"k{i:08d}" for i in range(_ROWS)]
        own = backend.get_connection()
        # no busy handler on this thread's connection, the one select_by_id reads through too: a read that meets the
        # writer's lock raises SQLITE_BUSY at once rather than sleeping, so waiting is an error, not a duration
        own.execute("PRAGMA busy_timeout=0")
        writer = subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(path), str(_ROWS)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        committed = "p"
        try:
            for round_ in range(1, _ROUNDS + 1):
                assert _command(writer, "next") == f"holding w{round_}"
                assert _writer_holds_the_lock(path), "the writer answered without holding the write lock"
                for index in range(_READS_A_ROUND):
                    key = keys[(round_ * _READS_A_ROUND + index) * 7919 % _ROWS]
                    try:
                        if reader == "statement":
                            rows = own.execute("SELECT member_id FROM wal_rows WHERE id = ?", (key,)).fetchall()
                            seen = rows[0][0] if rows else None
                        else:
                            row = backend.select_by_id("wal_rows", key)
                            seen = row["member_id"] if row is not None else None
                    except sqlite3.OperationalError as exc:
                        if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                            raise
                        pytest.fail(
                            f"read {index} of round {round_} met the writer's lock: it would have waited ({exc})"
                        )
                    # the last commit, never the open transaction's rows and never a miss mid-rewrite
                    assert seen == committed, f"read {key} as {seen!r}, the last commit wrote {committed!r}"
                # the writer still held the lock after every read returned: the reads ran inside its transaction
                assert _writer_holds_the_lock(path), "the writer let the lock go while the reader read"
                committed = f"w{round_}"
            assert _command(writer, "stop") == "stopped"
            writer.wait(timeout=_REPLY_SECONDS)
        finally:
            if writer.poll() is None:
                writer.kill()
            writer.communicate(timeout=_REPLY_SECONDS)
        # the reader's own connection sees the writer's final commit
        assert [tuple(row) for row in own.execute("SELECT DISTINCT member_id FROM wal_rows")] == [(committed,)]
        backend.reset()

    @pytest.mark.loop_timing
    def test_a_write_costs_about_what_it_did_on_memdb(self, tmp_path: Path) -> None:
        backend = _backend(tmp_path)
        keys = [f"k{i:08d}" for i in range(_ROWS)]
        memdb = sqlite3.connect(f"file:/wal_baseline_{uuid.uuid4().hex[:8]}?vfs=memdb", uri=True, isolation_level=None)
        memdb.execute("CREATE TABLE wal_rows (id TEXT PRIMARY KEY, member_id TEXT, body TEXT)")
        memdb.executemany("INSERT INTO wal_rows VALUES (?,?,?)", [(key, "p", _PAD) for key in keys])

        deletes = [(key,) for key in keys]
        rows = [(key, "w", _PAD) for key in keys]

        def best(work: object, rounds: int = 5) -> float:
            taken = []
            for _ in range(rounds):
                started = time.perf_counter()
                work()  # type: ignore[operator]
                taken.append(time.perf_counter() - started)
            return min(taken)

        on_memdb = best(lambda: _rewrite(memdb, deletes, rows))
        on_file = best(lambda: _rewrite(backend.get_connection(), deletes, rows))
        backend.reset()
        memdb.close()
        assert on_file < on_memdb * _WRITE_RATIO_MAX, (
            f"rewriting {_ROWS} rows took {on_file * 1000:.1f} ms on the WAL file, {on_memdb * 1000:.1f} ms on memdb"
        )
