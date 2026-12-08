"""A shared Arrow pool's replacement starts on the side: a worker past its bound keeps taking jobs while the fresh
generation starts on a thread, the fresh one takes over once every worker of it answered a job, and the old one
finishes what it was given and exits. A dead worker's replacement starts as the death is heard, never at the next
job. One replacement at a time; close() during one leaves no process.

The start is held, where a test needs it in flight, by the pool's initializer (``jobs.held_start``): a worker of a
generation started after the test made ``hold`` stays in its start until ``let-start``. So "a job waits for no start" is
shown by structure, not by a clock: with the start held, a job that waited for it would never return.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import subprocess
import time
from collections.abc import Callable, Collection
from pathlib import Path

import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import SharedArrowPool, SharedArrowStore

#: a worker's bound no real worker reaches, and what a worker past it reads (``jobs.holds_past``)
_BOUND = 1 << 40
_PAST = 1 << 41

#: the longest a job that waits for no start may take, seconds: a held start never ends within it (``_wait_for``'s
#: minute), so a job that waited for one fails here
_NO_START = 30.0


async def _until(condition: Callable[[], bool], what: str, seconds: float = 30.0) -> None:
    """wait until ``condition()`` holds."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"never: {what}")
        await asyncio.sleep(0.01)


def _gone(pid: int) -> bool:
    """whether process ``pid`` has exited and been collected."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def _started(signals: Path) -> frozenset[int]:
    """the workers that started, as ``jobs.held_start`` noted them."""
    return frozenset(int(path.name.removeprefix("started-")) for path in signals.glob("started-*"))


@pytest.fixture
def signals(tmp_path: Path) -> Path:
    """the jobs' signal directory."""
    where = tmp_path / "signals"
    where.mkdir()
    return where


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    """a store in the test's directory."""
    return SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20)


def _pool(store: SharedArrowStore, signals: Path, workers: int = 1) -> SharedArrowPool:
    """a pool whose workers' starts the test can hold (``jobs.held_start``)."""
    return SharedArrowPool(
        store,
        workers=workers,
        private_bytes=_BOUND,
        name="replacing",
        initializer=jobs.held_start,
        initargs=(str(signals),),
    )


class TestAWorkerPastItsBoundServesWhileItsReplacementStarts:
    async def test_a_job_right_after_runs_on_the_existing_worker_and_waits_for_no_start(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """Flips if a job given right after a worker passed its bound waits for the replacement's processes (the next
        job started the fresh pool and waited for it: 13-147 ms a job on an M4 laptop, 2026-12-03)."""
        pool = _pool(store, signals)
        try:
            await pool.run(jobs.process_id, read=False)
            (signals / "hold").touch()
            past = (await pool.run(jobs.holds_past, _PAST, read=False)).value
            waited = pool.waited_for_start

            beside = (await asyncio.wait_for(pool.run(jobs.process_id, read=False), _NO_START)).value

            assert beside == past, "the job ran on the worker past its bound, its replacement still starting"
            assert pool.waited_for_start == waited, "no job waited for a start"
            assert pool.replacing
            assert pool.replaced == 1
        finally:
            (signals / "let-start").touch()
            await pool.close()

    async def test_a_job_on_a_worker_being_replaced_skips_the_in_place_release(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """Flips if a worker of a generation being replaced is still judged after each job: its release in place (a
        full collection) cost 71 ms median a job on an M4 laptop while its replacement started (2026-12-03)."""
        pool = _pool(store, signals)
        try:
            await pool.run(jobs.process_id, read=False)
            (signals / "hold").touch()
            past = (await pool.run(jobs.holds_past, _PAST, read=False)).value
            assert pool.replacing

            ran = (await asyncio.wait_for(pool.run(jobs.notes_a_release, str(signals), read=False), _NO_START)).value

            assert ran == past, "the job ran on the worker being replaced"
            assert not (signals / f"released-{past}").exists(), "a worker being replaced was released in place"
        finally:
            (signals / "let-start").touch()
            await pool.close()

    async def test_the_replacement_becomes_current_and_the_old_worker_exits_with_no_job_asked(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """Flips if the worker past its bound stays, holding its memory, until a next job comes to replace it."""
        pool = _pool(store, signals)
        try:
            past = (await pool.run(jobs.holds_past, _PAST, read=False)).value
            await _until(lambda: _gone(past), "the worker past its bound exited, no job asked for")
            assert not pool.replacing

            fresh = (await pool.run(jobs.process_id, read=False)).value

            assert fresh != past
            assert fresh in _started(signals)
            assert pool.replaced == 1
            assert pool.waited_for_start == 1, "only the pool's first job waited, for the first workers"
        finally:
            await pool.close()

    async def test_a_worker_past_its_bound_does_not_serve_for_ever(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """the bound is still enforced: jobs keep coming, and within a start's time they run on a fresh worker."""
        pool = _pool(store, signals)
        try:
            past = (await pool.run(jobs.holds_past, _PAST, read=False)).value
            deadline = time.monotonic() + 30
            ran = past
            while ran == past and time.monotonic() < deadline:
                ran = (await pool.run(jobs.process_id, read=False)).value
            assert ran != past, "a worker past its bound still served 30 s on"
            await _until(lambda: _gone(past), "the worker past its bound exited")
        finally:
            await pool.close()

    async def test_a_burst_past_the_bound_starts_one_replacement(self, store: SharedArrowStore, signals: Path) -> None:
        """Flips if a burst of jobs past the bound starts more than one generation, or waits for the one starting."""
        pool = _pool(store, signals, workers=2)
        try:
            await asyncio.gather(*(pool.run(jobs.process_id, read=False) for _ in range(2)))
            first = _started(signals)
            (signals / "hold").touch()

            pasts = await asyncio.wait_for(
                asyncio.gather(*(pool.run(jobs.holds_past, _PAST, read=False) for _ in range(8))), _NO_START
            )

            assert {result.value for result in pasts} <= first, "every job of the burst ran on the old workers"
            assert pool.replacing
            await _until(lambda: len(_started(signals)) == 4, "the one replacement's two workers started")
            (signals / "let-start").touch()
            await _until(lambda: not pool.replacing, "the replacement current")
            assert len(_started(signals)) == 4, "one generation of two replaced the first two; no other started"
            assert pool.replaced == 1
            await _until(lambda: all(_gone(pid) for pid in first), "the old workers exited")
        finally:
            (signals / "let-start").touch()
            await pool.close()


class TestADeadWorkersReplacementStartsAtOnce:
    async def test_a_dead_worker_starts_its_replacement_before_any_job_asks(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """Flips if a worker that died idle is replaced only when the next job asks, which then waits for the start."""
        pool = _pool(store, signals)
        try:
            dead = (await pool.run(jobs.process_id, read=False)).value
            os.kill(dead, signal.SIGKILL)
            await _until(lambda: len(_started(signals)) == 2, "a fresh worker started, no job asked for")
            await _until(lambda: not pool.replacing, "the replacement current")
            waited = pool.waited_for_start

            fresh = (await pool.run(jobs.process_id, read=False)).value

            assert fresh != dead
            assert fresh in _started(signals)
            assert pool.waited_for_start == waited, "the job found the replacement ready"
            assert pool.replaced == 1
        finally:
            await pool.close()


class TestCloseDuringAReplacement:
    async def test_close_while_a_replacement_starts_ends_both_generations(
        self, store: SharedArrowStore, signals: Path
    ) -> None:
        """Flips if close() while a replacement starts leaves a process of either generation running, or the pool
        takes a job after it."""
        before = {child.pid for child in multiprocessing.active_children()}
        pool = _pool(store, signals)
        await pool.run(jobs.process_id, read=False)
        (signals / "hold").touch()
        past = (await pool.run(jobs.holds_past, _PAST, read=False)).value
        await _until(lambda: len(_started(signals)) == 2, "the replacement's worker held in its start")
        assert pool.replacing
        starting = next(iter(_started(signals) - {past}))

        closing = asyncio.ensure_future(pool.close())
        (signals / "let-start").touch()
        await asyncio.wait_for(closing, _NO_START)

        left = {child.pid for child in multiprocessing.active_children()} - before
        assert left == set(), "close() left a worker of the pool running"
        assert _gone(past) and _gone(starting)
        with pytest.raises(RuntimeError, match="closed"):
            await pool.run(jobs.process_id, read=False)


#: how long a broken generation's survivor may take to be reaped, and close() to return, seconds. The hang this
#: guards is for ever (a waiting shutdown that never returns), so the bound is generous: it is no speed budget
_REAPED = 15.0

#: kills of each worker's slot in turn: the hang needs the killed worker to be the one holding the call queue's read
#: lock (about one kill in two on the old code), so several rounds hit it whichever slot holds it
_ROUNDS = 5

#: how long the fork server stays stopped once the replacement began, seconds: time for the old generation's executor
#: to take the reaping's shutdown before it can hear the death. Only the old code's failure leans on it; the reaping
#: ends on the fixed code however long it is
_UNHEARD = 0.5


def _stopped(pid: int) -> bool:
    """whether process ``pid`` is stopped (``SIGSTOP``): Linux's ``/proc/<pid>/stat``, else ``ps``."""
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        # the state follows the command's closing parenthesis (the command may hold spaces or parentheses itself)
        return stat.read_text().rpartition(")")[2].split()[0] == "T"
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout
    return state.strip().startswith("T")


class TestADeadWorkersGenerationIsReapedWhole:
    @pytest.mark.parametrize("victim", [0, 1], ids=["first-worker", "second-worker"])
    async def test_an_idle_workers_death_heard_first_by_its_lifeline_ends_its_survivor(
        self, store: SharedArrowStore, signals: Path, victim: int
    ) -> None:
        """Flips if the reaping of a generation one of whose idle workers died shuts it down politely: an idle
        worker waits for a job holding the executor's call queue's read lock, and when the killed one held it the
        survivor never reads its shutdown sentinel. The executor terminates the survivors itself only when it hears
        the death before the shutdown; the lifeline is heard first when the fork server, which tells the executor of
        a death, is slow (here: stopped). Then the waiting shutdown, and close() that joins every reaper, never
        return, and the old survivor lives on. 8 of 10 such shutdowns hung in a stdlib-only script (2026-12-04)."""
        before = {child.pid for child in multiprocessing.active_children()}
        pool = _pool(store, signals, workers=2)
        seen: frozenset[int] = frozenset()
        hung: list[int] = []
        try:
            for round_ in range(_ROUNDS):
                ran = await asyncio.gather(*(pool.run(jobs.process_and_parent, read=False) for _ in range(2)))
                server = ran[0].value[1]
                await _until(lambda: len(_started(signals)) == len(seen) + 2, "a generation's two workers started")
                await _until(lambda: not pool.replacing, "the generation current")
                generation = sorted(_started(signals) - seen)
                seen = _started(signals)
                os.kill(server, signal.SIGSTOP)
                try:
                    await _until(lambda: _stopped(server), "the fork server stopped")
                    os.kill(generation[victim], signal.SIGKILL)
                    await _until(lambda: pool.replaced == round_ + 1, "the death heard, the replacement begun")
                    await asyncio.sleep(_UNHEARD)
                finally:
                    os.kill(server, signal.SIGCONT)
                try:
                    await _until(lambda: all(_gone(pid) for pid in generation), "the old generation reaped", _REAPED)
                except AssertionError:
                    hung.append(generation[1 - victim])
                    # free the stuck reaper, so the rounds after and close() run on
                    for pid in generation:
                        if not _gone(pid):
                            os.kill(pid, signal.SIGKILL)
            assert hung == [], f"{len(hung)} of {_ROUNDS} dead workers' survivors outlived their reaping: {hung}"
            await asyncio.wait_for(pool.close(), _REAPED)
            left = {child.pid for child in multiprocessing.active_children()} - before
            assert left == set(), "close() left a worker of the pool running"
            assert all(_gone(pid) for pid in seen), "a worker of some generation outlived close()"
        finally:
            for pid in _started(signals):
                if not _gone(pid):
                    os.kill(pid, signal.SIGKILL)
            await asyncio.wait_for(pool.close(), _REAPED)


#: closes per worker slot, each of a fresh generation: the hang needs the killed worker to be the one holding the call
#: queue's read lock, about one kill in two, so 5 rounds of each slot hit it whichever slot holds it
_CLOSES = 5


def _kill_left(pids: Collection[int]) -> None:
    """kill (``SIGKILL``) and resume (``SIGCONT``, for a stopped one) every process of ``pids`` still running."""
    for pid in pids:
        if not _gone(pid):
            os.kill(pid, signal.SIGKILL)
            os.kill(pid, signal.SIGCONT)


class TestADeathDuringCloseIsADeath:
    @pytest.mark.parametrize("victim", [0, 1], ids=["first-worker", "second-worker"])
    async def test_close_right_after_an_idle_workers_death_returns_and_leaves_no_worker(
        self, tmp_path: Path, signals: Path, victim: int
    ) -> None:
        """Flips if a worker's end with no goodbye, heard once close() began, is taken for an exit as asked: the
        close's polite shutdown then joins the survivor, which never reads its stop sentinel when the dead worker held
        the call queue's read lock, and close() never returns. 3 of 10 such closes hung in a script (2026-12-04).

        The order is forced: the generation's workers and the fork server (which tells the executor of a death) are
        stopped while close() begins and its shutdown sends the stop sentinels, so the lifeline's end is heard with
        the pool closing and the executor already joining. Only the old code's failure leans on the pause; the fixed
        close returns however long it is."""
        before = {child.pid for child in multiprocessing.active_children()}
        seen: frozenset[int] = frozenset()
        hung: list[int] = []
        try:
            for round_ in range(_CLOSES):
                store = SharedArrowStore(tmp_path / f"shm-{round_}", max_bytes=16 << 20)
                pool = _pool(store, signals, workers=2)
                ran = await asyncio.gather(*(pool.run(jobs.process_and_parent, read=False) for _ in range(2)))
                server = ran[0].value[1]
                await _until(lambda: len(_started(signals)) == len(seen) + 2, "a generation's two workers started")
                generation = sorted(_started(signals) - seen)
                seen = _started(signals)
                held = [server, *generation]
                for pid in held:
                    os.kill(pid, signal.SIGSTOP)
                try:
                    await _until(lambda: all(_stopped(pid) for pid in held), "the workers and the fork server stopped")
                    closing = asyncio.ensure_future(pool.close())
                    await asyncio.sleep(_UNHEARD)
                    os.kill(generation[victim], signal.SIGKILL)
                finally:
                    for pid in held:
                        if not _gone(pid):
                            os.kill(pid, signal.SIGCONT)
                try:
                    await asyncio.wait_for(asyncio.shield(closing), _REAPED)
                except TimeoutError:
                    hung.append(generation[1 - victim])
                    # free the stuck close, so the rounds after run on
                    _kill_left(generation)
                    await asyncio.wait_for(closing, _REAPED)
                assert all(_gone(pid) for pid in generation), "a worker outlived close()"
            assert hung == [], f"{len(hung)} of {_CLOSES} closes right after a worker's death hung: {hung}"
            left = {child.pid for child in multiprocessing.active_children()} - before
            assert left == set(), "close() left a process of the pool running"
        finally:
            _kill_left(_started(signals))


class TestAHealthyCloseIsPolite:
    async def test_every_worker_of_a_healthy_generation_exits_by_itself(
        self, tmp_path: Path, signals: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Flips if close() kills a healthy generation's workers: each worker says goodbye on its lifeline as it
        exits as asked, and an end with no goodbye is taken for a death, whose generation is killed. A worker that
        exits as asked may be finishing its exit; killing it is for a broken generation only."""
        killed: list[object] = []
        monkeypatch.setattr("threetears.core.shared_arrow.kill_live_workers", killed.append)
        seen: frozenset[int] = frozenset()
        try:
            for round_ in range(_CLOSES):
                store = SharedArrowStore(tmp_path / f"shm-{round_}", max_bytes=16 << 20)
                pool = _pool(store, signals, workers=2)
                await asyncio.gather(*(pool.run(jobs.process_id, read=False) for _ in range(4)))
                await _until(lambda: len(_started(signals)) == len(seen) + 2, "a generation's two workers started")
                generation = _started(signals) - seen
                seen = _started(signals)

                await asyncio.wait_for(pool.close(), _REAPED)

                assert all(_gone(pid) for pid in generation), "a worker outlived close()"
            assert killed == [], f"{len(killed)} of {_CLOSES} healthy closes killed their workers"
        finally:
            _kill_left(_started(signals))
