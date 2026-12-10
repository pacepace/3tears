"""A shared Arrow pool's workers: forked by the fork server, never by the serving process, each exiting when the
serving process dies; and handed out a job at a time, a reader's job ahead of every background job waiting, an
ordinary background job ahead of every whole rewrite's."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import JobKind, SharedArrowPool, SharedArrowStore, _Turns, job_kind

#: a serving process holding a pool of two workers over a store at ``argv[1]``: prints its pid, then each worker's
#: pid and its parent's, then waits to be killed
_SERVING = textwrap.dedent(
    """
    import asyncio
    import os
    import sys
    import time

    from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore


    def pids(context, pause):
        time.sleep(pause)
        return os.getpid(), os.getppid()


    async def main(root):
        pool = SharedArrowPool(SharedArrowStore(root, max_bytes=16 << 20), workers=2, private_bytes=1 << 40, name="s")
        ran = await asyncio.gather(*(pool.run(pids, 0.3, read=False) for _ in range(4)))
        workers = sorted({result.value for result in ran})
        print(os.getpid(), " ".join(f"{worker}:{server}" for worker, server in workers), flush=True)
        time.sleep(600)


    if __name__ == "__main__":
        asyncio.run(main(sys.argv[1]))
    """
)


def _alive(pid: int) -> bool:
    """whether ``pid`` is a live process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _until(condition: Callable[[], bool], what: str, seconds: float = 30.0) -> None:
    """wait until ``condition()`` holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"never: {what}")
        await asyncio.sleep(0.01)


@pytest.fixture
def where(tmp_path: Path) -> Path:
    """the test's directory: ``shm`` the store's root, ``signals`` the jobs' signal files."""
    (tmp_path / "signals").mkdir()
    return tmp_path


@pytest.fixture
async def single(where: Path) -> AsyncIterator[SharedArrowPool]:
    """one worker over a store, shut down after the test."""
    made = SharedArrowPool(
        SharedArrowStore(where / "shm", max_bytes=16 << 20), workers=1, private_bytes=1 << 40, name="single"
    )
    yield made
    await made.close()


class TestWorkersAreForkedByTheServer:
    async def test_every_worker_and_every_replacement_is_forked_by_the_fork_server(self, where: Path) -> None:
        """Flips if a pool's worker, its first or one replacing a worker past its bound, is a child of the serving
        process (a spawn: a fork_exec of the whole serving process under the interpreter lock)."""
        pool = SharedArrowPool(
            SharedArrowStore(where / "shm", max_bytes=16 << 20), workers=1, private_bytes=0, name="replaced"
        )
        try:
            ran = []
            for _ in range(3):
                ran.append((await pool.run(jobs.process_and_parent, read=False)).value)
                # its replacement starts on the side, this worker serving meanwhile: the next job waits for it to take
                # over, so each runs on a fresh worker
                await _until(lambda: not pool.replacing, "the replacement current")
        finally:
            await pool.close()

        assert pool.replaced >= 2, "every job's worker was past its bound: its pool should have been replaced"
        assert len({worker for worker, _ in ran}) == 3, ran
        assert os.getpid() not in {parent for _, parent in ran}, ran

    def test_the_workers_and_their_server_exit_within_5_seconds_of_the_serving_process_s_sigkill(
        self, where: Path
    ) -> None:
        """Flips if a pool's worker outlives its SIGKILLed serving process by 5 s (an orphan holding its memory), or
        the fork server outlives its last worker."""
        script = where / "serving.py"
        script.write_text(_SERVING, encoding="utf-8")
        serving = subprocess.Popen([sys.executable, str(script), str(where / "shm")], stdout=subprocess.PIPE, text=True)
        watched: set[int] = set()
        try:
            assert serving.stdout is not None
            said, *pairs = serving.stdout.readline().split()
            workers = [tuple(int(pid) for pid in pair.split(":")) for pair in pairs]
            assert workers, "the pool started no worker"
            assert int(said) == serving.pid
            watched = {pid for pair in workers for pid in pair}
            assert serving.pid not in watched, "the serving process forked its workers itself"
            os.kill(serving.pid, signal.SIGKILL)
            serving.wait()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and any(_alive(pid) for pid in watched):
                time.sleep(0.1)
            left = sorted(pid for pid in watched if _alive(pid))
        finally:
            if serving.poll() is None:
                serving.kill()
            for pid in watched:
                if _alive(pid):
                    os.kill(pid, signal.SIGKILL)
        assert left == [], f"workers or their server outlived the serving process: {left}"


class TestReadersGoFirst:
    async def test_readers_submitted_behind_passes_start_before_them_in_their_order(
        self, single: SharedArrowPool, where: Path
    ) -> None:
        """Flips if a reader's job waits behind background jobs submitted before it, or either kind runs out of the
        order it was submitted in."""
        signals, started = where / "signals", where / "started"
        busy = asyncio.ensure_future(
            single.run(jobs.note_start_then_wait, str(started), "busy", str(signals), read=False)
        )
        await _until(lambda: started.exists(), "the busy job started")
        queued = []
        submitted = [("pass-0", False), ("pass-1", False), ("reader-0", True), ("pass-2", False), ("reader-1", True)]
        for name, reader in submitted:
            run = single.run(jobs.note_start, str(started), name, read=False, reader=reader)
            queued.append(asyncio.ensure_future(run))
            # the run asks for its turn at its first step: each asks in the order submitted
            await asyncio.sleep(0)

        (signals / "go").touch()
        await asyncio.gather(busy, *queued)

        assert started.read_text(encoding="utf-8").split() == [
            "busy",
            "reader-0",
            "reader-1",
            "pass-0",
            "pass-1",
            "pass-2",
        ]

    async def test_a_waiting_job_whose_caller_stops_waiting_never_runs_and_holds_no_worker(
        self, single: SharedArrowPool, where: Path
    ) -> None:
        """Flips if a job cancelled while waiting for a worker still runs, or keeps the turn it never used, so the
        jobs after it wait for ever."""
        signals, started = where / "signals", where / "started"
        busy = asyncio.ensure_future(
            single.run(jobs.note_start_then_wait, str(started), "busy", str(signals), read=False)
        )
        await _until(lambda: started.exists(), "the busy job started")
        dropped = asyncio.ensure_future(single.run(jobs.note_start, str(started), "dropped", read=False, reader=True))
        await asyncio.sleep(0)
        kept = asyncio.ensure_future(single.run(jobs.note_start, str(started), "kept", read=False))
        await asyncio.sleep(0)
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped

        (signals / "go").touch()
        await asyncio.wait_for(asyncio.gather(busy, kept), timeout=30)
        await asyncio.wait_for(single.run(jobs.note_start, str(started), "after", read=False), timeout=30)

        assert started.read_text(encoding="utf-8").split() == ["busy", "kept", "after"]


def _given(*turns: Future[None]) -> list[bool]:
    """whether each turn was given its worker (done, not cancelled)."""
    return [turn.done() and not turn.cancelled() for turn in turns]


def _waiting_gauge(pool: str, kind: str) -> float | None:
    """the ``threetears_shared_arrow_jobs_waiting`` gauge's value for ``pool`` and ``kind``."""
    return REGISTRY.get_sample_value("threetears_shared_arrow_jobs_waiting", {"pool": pool, "kind": kind})


class TestRewritesGoAfterOrdinaryJobs:
    def test_an_ordinary_job_asked_later_is_given_a_worker_before_every_waiting_rewrite_job(self) -> None:
        """Flips if a free worker goes to a rewrite's job waiting while an ordinary job asked after it waits: the
        live loads queued behind a reset's rewrite."""
        turns = _Turns(2, "rewrite-later")
        busy = [turns.ask(False, JobKind.REWRITE), turns.ask(False)]
        rewrites = [turns.ask(False, JobKind.REWRITE) for _ in range(3)]
        ordinary = turns.ask(False)
        assert _given(*busy) == [True, True]
        assert _given(*rewrites, ordinary) == [False, False, False, False]

        turns.give_back()
        assert _given(ordinary, *rewrites) == [True, False, False, False]
        for served in range(1, 4):
            turns.give_back()
            assert _given(*rewrites) == [True] * served + [False] * (3 - served)

    def test_a_running_rewrite_job_keeps_its_worker_when_an_ordinary_job_arrives(self) -> None:
        """Flips if an ordinary job's arrival takes a worker from a rewrite's job already given it, or is given a
        worker none has handed back."""
        turns = _Turns(2, "rewrite-running")
        running = [turns.ask(False, JobKind.REWRITE), turns.ask(False, JobKind.REWRITE)]
        ordinary = turns.ask(False)

        assert _given(*running) == [True, True], "a given turn is never taken back"
        assert _given(ordinary) == [False], "no worker was handed back"
        assert turns.waiting() == {"reader": 0, "background": 1, "rewrite": 0}
        turns.give_back()
        assert _given(ordinary) == [True]

    def test_with_no_ordinary_job_waiting_every_worker_serves_rewrite_jobs(self) -> None:
        """Flips if a worker is held back from a rewrite's jobs while nothing else waits: free workers, and every
        worker handed back, go to them."""
        turns = _Turns(2, "rewrite-alone")
        first = [turns.ask(False, JobKind.REWRITE) for _ in range(2)]
        assert _given(*first) == [True, True], "both free workers serve the rewrite"

        rewrites = [turns.ask(False, JobKind.REWRITE) for _ in range(2)]
        turns.give_back()
        turns.give_back()
        assert _given(*rewrites) == [True, True], "both workers handed back serve the rewrite"
        assert turns.waiting() == {"reader": 0, "background": 0, "rewrite": 0}

    def test_each_kind_keeps_its_order_and_readers_go_first(self) -> None:
        """Flips if a reader's job waits behind a background one (whatever its kind), or any kind is served out of
        the order it asked in."""
        turns = _Turns(1, "rewrite-order")
        busy = turns.ask(False)
        asked = [
            ("rewrite-0", turns.ask(False, JobKind.REWRITE)),
            ("pass-0", turns.ask(False)),
            ("reader-0", turns.ask(True)),
            ("rewrite-1", turns.ask(False, JobKind.REWRITE)),
            ("reader-1", turns.ask(True, JobKind.REWRITE)),
            ("pass-1", turns.ask(False, JobKind.BACKGROUND)),
        ]
        assert _given(busy) == [True]
        served = []
        for _ in asked:
            turns.give_back()
            served += [name for name, turn in asked if _given(turn) == [True] and name not in served]

        assert served == ["reader-0", "reader-1", "pass-0", "pass-1", "rewrite-0", "rewrite-1"]

    def test_the_waiting_counts_and_gauge_say_the_jobs_waiting_by_kind(self) -> None:
        """Flips if the counts or the gauge miss a job waiting, keep one that was given its worker, or keep one whose
        caller stopped waiting."""
        turns = _Turns(1, "rewrite-counts")
        turns.ask(False)
        rewrites = [turns.ask(False, JobKind.REWRITE) for _ in range(3)]
        ordinary = turns.ask(False)
        reader = turns.ask(True)
        assert turns.waiting() == {"reader": 1, "background": 1, "rewrite": 3}
        assert [_waiting_gauge("rewrite-counts", kind) for kind in ("reader", "background", "rewrite")] == [1, 1, 3]

        assert turns.withdraw(rewrites[1]), "a waiting turn is withdrawn"
        assert rewrites[1].cancelled()
        assert turns.waiting() == {"reader": 1, "background": 1, "rewrite": 2}
        assert _waiting_gauge("rewrite-counts", "rewrite") == 2

        turns.give_back()
        turns.give_back()
        assert _given(reader, ordinary) == [True, True]
        assert turns.waiting() == {"reader": 0, "background": 0, "rewrite": 2}
        assert [_waiting_gauge("rewrite-counts", kind) for kind in ("reader", "background", "rewrite")] == [0, 0, 2]
        assert not turns.withdraw(ordinary), "a turn already given is the caller's to give back"

        turns.give_back()
        turns.give_back()
        assert _given(*rewrites) == [True, False, True]
        assert turns.waiting() == {"reader": 0, "background": 0, "rewrite": 0}
        assert _waiting_gauge("rewrite-counts", "rewrite") == 0

    async def test_jobs_submitted_under_job_kind_wait_behind_ordinary_ones_and_readers(
        self, single: SharedArrowPool, where: Path
    ) -> None:
        """Flips if run does not read the kind its caller set (job_kind), or a rewrite's job is given the worker
        ahead of an ordinary or a reader's job waiting, or any kind runs out of the order it was submitted in. The
        pool's waiting counts say each queue meanwhile."""
        signals, started = where / "signals", where / "started"
        busy = asyncio.ensure_future(
            single.run(jobs.note_start_then_wait, str(started), "busy", str(signals), read=False)
        )
        await _until(lambda: started.exists(), "the busy job started")
        queued = []
        submitted = [
            ("rewrite-0", False, JobKind.REWRITE),
            ("pass-0", False, JobKind.BACKGROUND),
            ("rewrite-1", False, JobKind.REWRITE),
            ("reader-0", True, JobKind.REWRITE),
            ("pass-1", False, None),
        ]
        for name, reader, kind in submitted:
            run = single.run(jobs.note_start, str(started), name, read=False, reader=reader)
            if kind is None:
                queued.append(asyncio.ensure_future(run))
            else:
                # the task copies the context as it is made: inside the block, the kind with it
                with job_kind(kind):
                    queued.append(asyncio.ensure_future(run))
            # the run asks for its turn at its first step: each asks in the order submitted
            await asyncio.sleep(0)
        assert single.waiting == {"reader": 1, "background": 2, "rewrite": 2}

        (signals / "go").touch()
        await asyncio.gather(busy, *queued)

        assert started.read_text(encoding="utf-8").split() == [
            "busy",
            "reader-0",
            "pass-0",
            "pass-1",
            "rewrite-0",
            "rewrite-1",
        ]
        assert single.waiting == {"reader": 0, "background": 0, "rewrite": 0}

    async def test_a_running_rewrite_job_ends_whole_when_an_ordinary_job_arrives(
        self, single: SharedArrowPool, where: Path
    ) -> None:
        """Flips if a rewrite's job running in the worker is stopped, failed or overtaken by an ordinary job that
        arrives while it runs."""
        signals, started = where / "signals", where / "started"
        with job_kind(JobKind.REWRITE):
            running = asyncio.ensure_future(
                single.run(jobs.note_start_then_wait, str(started), "rewrite", str(signals), read=False)
            )
        await _until(lambda: started.exists(), "the rewrite's job started")
        ordinary = asyncio.ensure_future(single.run(jobs.note_start, str(started), "ordinary", read=False))
        await asyncio.sleep(0)
        assert single.waiting == {"reader": 0, "background": 1, "rewrite": 0}
        assert not running.done()

        (signals / "go").touch()
        ended = await running
        await ordinary

        assert ended.value is None and ended.segment is None
        assert started.read_text(encoding="utf-8").split() == ["rewrite", "ordinary"]
