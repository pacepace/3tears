"""A process's own memory report (:mod:`threetears.core.process_memory`): its buckets read from a fake ``/proc``, the
high-water between reports, the job named, the buckets it cannot read absent, its thread stopped on close (and on an
awaited ``aclose``, off the loop), never on an event loop; and a real pool's worker reporting under its pool's role."""

from __future__ import annotations

import asyncio
import functools
import itertools
import os
import threading
import time
from pathlib import Path

import pytest

from threetears.core.process_memory import (
    MemoryReporter,
    job_name,
    job_running,
    register_duckdb,
    start_memory_report,
    unregister_duckdb,
)
from threetears.core.process_workers import ProcessWorkers
from threetears.core.shared_arrow import JobContext, SharedArrowPool, SharedArrowStore

_STATUS = """Name:\tpython3
VmPeak:\t 6000000 kB
VmRSS:\t {resident} kB
RssAnon:\t 1000000 kB
RssFile:\t 200000 kB
RssShmem:\t 1800000 kB
VmHWM:\t 3100000 kB
"""

_ROLLUP = """55a4c7a0e000-7ffd3b5fd000 ---p 00000000 00:00 0                          [rollup]
Rss:             3000000 kB
Pss:             1500000 kB
Pss_Anon:        1000000 kB
Pss_File:         100000 kB
Pss_Shmem:        400000 kB
Shared_Clean:     150000 kB
"""

#: the page size ``/proc/self/statm`` counts in, here
_PAGE = os.sysconf("SC_PAGE_SIZE")


# parity-exempt: stands in for one function (the reporter's ``read``: a /proc path to its text), not a class with a protocol to match
class _FakeProc:
    """a fake ``/proc``: each file's text, or missing (``FileNotFoundError``); the resident pages settable, which
    ``statm`` and ``status`` both say."""

    def __init__(self, *, rollup: bool = True, statm: bool = True) -> None:
        self.resident_pages = 1000
        self._rollup = rollup
        self._statm = statm

    def read(self, path: str) -> str:
        """
        :param path: the file
        :ptype path: str
        :return: its text
        :rtype: str
        :raises FileNotFoundError: for a file this fake has not
        """
        texts = {"/proc/self/status": _STATUS.format(resident=self.resident_pages * _PAGE // 1024)}
        if self._rollup:
            texts["/proc/self/smaps_rollup"] = _ROLLUP
        if self._statm:
            texts["/proc/self/statm"] = f"9000 {self.resident_pages} 300 4 0 500 0\n"
        if path not in texts:
            raise FileNotFoundError(path)
        return texts[path]


def _heap() -> tuple[int, int, int]:
    """
    :return: a fake glibc heap: 64 MiB in use, 32 MiB freed and held, 8 MiB mmapped
    :rtype: tuple[int, int, int]
    """
    return 64 << 20, 32 << 20, 8 << 20


def _no_heap() -> None:
    """
    :return: no glibc here
    :rtype: None
    """
    return None


def _reporter(proc: _FakeProc, **kwargs: object) -> MemoryReporter:
    """
    :param proc: the fake ``/proc``
    :ptype proc: _FakeProc
    :param kwargs: the reporter's other arguments
    :ptype kwargs: object
    :return: a reporter reading it, its thread not started
    :rtype: MemoryReporter
    """
    return MemoryReporter("compute", read=proc.read, heap=kwargs.pop("heap", _heap), **kwargs)  # type: ignore[arg-type]


def test_buckets_are_parsed_from_proc() -> None:
    report = _reporter(_FakeProc()).report()
    reading = report.reading
    assert reading.get("resident") == 1000 * _PAGE
    assert reading.get("anonymous") == 1000000 * 1024
    assert reading.get("file_mapped") == 200000 * 1024
    assert reading.get("shared_memory") == 1800000 * 1024
    assert reading.get("proportional") == 1500000 * 1024
    assert reading.get("proportional_shared_memory") == 400000 * 1024
    assert (reading.get("heap_in_use"), reading.get("heap_free_held"), reading.get("heap_mmapped")) == _heap()
    assert (reading.get("python_blocks") or 0) > 0
    assert report.role == "compute"


def test_high_water_is_the_most_sampled_and_starts_again_after_a_report() -> None:
    proc = _FakeProc()
    reporter = _reporter(proc)
    for pages in (1000, 5000, 2000):
        proc.resident_pages = pages
        reporter.sample()
    assert reporter.report().high_water == 5000 * _PAGE
    proc.resident_pages = 300
    reporter.sample()
    proc.resident_pages = 10
    # the report's own reading is among what it judges
    assert reporter.report().high_water == 300 * _PAGE
    proc.resident_pages = 700
    assert reporter.report().high_water == 700 * _PAGE


def test_a_report_names_the_job_now_and_the_largest_since_the_last() -> None:
    proc = _FakeProc()
    reporter = _reporter(proc)
    with reporter.job("small_job"):
        proc.resident_pages = 1100
        reporter.sample()
    proc.resident_pages = 1000
    with reporter.job("big_job"):
        proc.resident_pages = 4000
        reporter.sample()
        proc.resident_pages = 1500
    proc.resident_pages = 1000
    with reporter.job("running_job"):
        proc.resident_pages = 1200
        reporter.sample()
        report = reporter.report()
    assert report.job_now == "running_job"
    assert report.largest_job == "big_job"
    assert report.largest_growth == 3000 * _PAGE
    # the largest starts again: the next report has only what ran since
    assert reporter.report().largest_job == "running_job"
    assert reporter.report().largest_job is None


def test_buckets_that_cannot_be_read_are_absent() -> None:
    report = _reporter(_FakeProc(rollup=False, statm=False), heap=_no_heap).report()
    names = {name for name, _ in report.reading.buckets}
    assert not names & {"proportional", "proportional_shared_memory", "heap_in_use", "heap_free_held", "heap_mmapped"}
    assert "resident" in names
    assert "duckdb" not in names


def test_the_reporter_thread_reports_and_stops_on_close() -> None:
    ticks = itertools.count(step=100)
    reporter = MemoryReporter(
        "query", report_seconds=0.01, sample_seconds=0.01, read=_FakeProc().read, heap=_heap, clock=lambda: next(ticks)
    ).start()
    deadline = time.monotonic() + 5
    while reporter.last is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert reporter.running
    reporter.close()
    assert not reporter.running
    assert reporter.last is not None and reporter.last.role == "query"
    said = reporter.last
    time.sleep(0.05)
    assert reporter.last is said


def test_a_report_never_runs_on_an_event_loop() -> None:
    reporter = _reporter(_FakeProc())

    async def on_loop() -> None:
        reporter.report()

    with pytest.raises(RuntimeError, match="event loop"):
        asyncio.run(on_loop())


# parity-exempt: stands in for one function (the reporter's ``read``), held mid-read until the test lets it go
class _HeldProc(_FakeProc):
    """a fake ``/proc`` whose reads, once ``hold`` is set, wait until ``release`` is set (at most 5 s): a sample in
    flight when the reporter is closed."""

    def __init__(self) -> None:
        super().__init__()
        self.hold = threading.Event()
        self.reading = threading.Event()
        self.release = threading.Event()
        self.released = False

    def read(self, path: str) -> str:
        """
        :param path: the file
        :ptype path: str
        :return: its text, once let go while held
        :rtype: str
        """
        if self.hold.is_set():
            self.reading.set()
            self.released = self.release.wait(timeout=5) or self.released
        return super().read(path)


def _held_reporter(proc: _HeldProc) -> tuple[MemoryReporter, threading.Thread]:
    """a started reporter reading ``proc``, and its thread (the one ``memory-report`` thread its start added).

    :param proc: the held fake ``/proc``
    :ptype proc: _HeldProc
    :return: the reporter and its thread
    :rtype: tuple[MemoryReporter, threading.Thread]
    """
    before = set(threading.enumerate())
    reporter = MemoryReporter("serving", report_seconds=60.0, sample_seconds=0.01, read=proc.read, heap=_heap).start()
    (thread,) = (made for made in threading.enumerate() if made not in before and made.name == "memory-report")
    return reporter, thread


async def test_aclose_stops_the_thread_off_the_loop_which_runs_meanwhile_and_twice_is_harmless() -> None:
    """Flips if ``aclose`` waits for the reporter's thread on the event loop's own thread (the sample in flight waits
    for a callback the loop runs, so a close held on the loop never sees it run), or returns before the thread ends."""
    proc = _HeldProc()
    reporter, thread = _held_reporter(proc)
    proc.hold.set()
    assert await asyncio.to_thread(proc.reading.wait, 5)
    asyncio.get_running_loop().call_soon(proc.release.set)
    await reporter.aclose()
    assert proc.released, "the loop did not run while the reporter's thread was waited for"
    assert not thread.is_alive()
    assert not reporter.running
    await reporter.aclose()
    assert not reporter.running


async def test_aclose_raises_a_close_that_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a failed close is swallowed: the caller awaiting it hears it."""
    reporter = _reporter(_FakeProc())

    def failing(self: MemoryReporter) -> None:
        raise OSError("the reporter's thread could not be stopped")

    monkeypatch.setattr(MemoryReporter, "close", failing)
    with pytest.raises(OSError, match="could not be stopped"):
        await reporter.aclose()


async def test_a_cancelled_aclose_still_stops_the_thread() -> None:
    """Flips if cancelling the awaiting caller stops the close half way: the close finishes on its thread."""
    proc = _HeldProc()
    reporter, thread = _held_reporter(proc)
    proc.hold.set()
    assert await asyncio.to_thread(proc.reading.wait, 5)
    closing = asyncio.ensure_future(reporter.aclose())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    proc.release.set()
    await asyncio.to_thread(thread.join, 5)
    assert not thread.is_alive(), "a cancelled aclose left the reporter's thread running"
    assert not reporter.running


def test_a_registered_duckdb_is_read_on_the_reporters_own_cursor() -> None:
    duckdb = pytest.importorskip("duckdb")
    reporter = start_memory_report("serving", report_seconds=60.0)
    try:
        with duckdb.connect(":memory:") as connection:
            assert register_duckdb(connection)
            connection.execute("CREATE TABLE held AS SELECT range AS n, repeat('x', 100) AS s FROM range(200000)")
            held = reporter.report().reading.get("duckdb")
            assert held is not None and held > 0
            unregister_duckdb(connection)
            assert reporter.report().reading.get("duckdb") == 0
    finally:
        reporter.close()


def _reported(seconds: float) -> tuple[str, str | None, str | None]:
    """a pool's job: waits past a few reports of its worker's reporter.

    :param seconds: how long it runs
    :ptype seconds: float
    :return: the worker's reporter's role, the job its last report named, and that report's largest job
    :rtype: tuple[str, str | None, str | None]
    """
    with job_running("nested"):
        time.sleep(seconds)
    # started already by the worker's start: the running one comes back, its role the pool's
    reporter = start_memory_report("unused")
    last = reporter.last
    return reporter.role, None if last is None else last.job_now, None if last is None else last.largest_job


def test_a_pool_worker_reports_under_its_pools_role() -> None:
    async def run() -> tuple[str, str | None, str | None]:
        workers = ProcessWorkers(workers=1, name="memory test", process_name="3t-memtest", memory_report_seconds=0.1)
        try:
            answer: tuple[str, str | None, str | None] = await workers.run(_reported, 0.6)
        finally:
            await workers.close()
        return answer

    role, job_now, largest = asyncio.run(run())
    assert role == "3t-memtest"
    # the pool marked the job (the nested mark inside it marks nothing over it)
    assert job_now is not None and job_now.endswith("_reported")
    assert largest is None or largest.endswith("_reported")


def _reported_in_store_worker(context: JobContext) -> tuple[str, str | None]:
    """a shared Arrow pool's job: its worker's reporter's role, and the job a report made now names.

    :param context: the job's context
    :ptype context: JobContext
    :return: the role, and the job named
    :rtype: tuple[str, str | None]
    """
    reporter = start_memory_report("unused")
    return reporter.role, reporter.report().job_now


def test_a_shared_arrow_pool_worker_reports_under_its_pools_role(tmp_path: Path) -> None:
    async def run() -> tuple[str, str | None]:
        pool = SharedArrowPool(
            SharedArrowStore(str(tmp_path / "shm"), max_bytes=16 << 20),
            workers=1,
            private_bytes=1 << 40,
            name="memory test computes",
            memory_report_seconds=0.1,
        )
        try:
            answer: tuple[str, str | None] = (await pool.run(_reported_in_store_worker, read=False)).value
        finally:
            await pool.close()
        return answer

    role, job_now = asyncio.run(run())
    # no process name given: the pool's name is the role
    assert role == "memory test computes"
    assert job_now is not None and job_now.endswith("_reported_in_store_worker")


def _tagged_in_store_worker(tag: str, context: JobContext) -> tuple[str, str | None]:
    """a shared Arrow pool's job given its first argument by ``functools.partial``.

    :param tag: bound by the partial
    :ptype tag: str
    :param context: the job's context
    :ptype context: JobContext
    :return: the tag, and the job a report made now names
    :rtype: tuple[str, str | None]
    """
    return tag, start_memory_report("unused").report().job_now


def test_a_job_handed_as_a_partial_runs_and_is_named_by_its_function(tmp_path: Path) -> None:
    """Flips if a pool names a job by an attribute a ``functools.partial`` lacks: every such job then failed in its
    worker with ``AttributeError: 'functools.partial' object has no attribute '__qualname__'`` (the hub's record
    encoding is handed so; a whole load failed on it, 2026-12-06)."""

    async def run() -> tuple[str, str | None]:
        pool = SharedArrowPool(
            SharedArrowStore(str(tmp_path / "shm"), max_bytes=16 << 20),
            workers=1,
            private_bytes=1 << 40,
            name="memory test partials",
            memory_report_seconds=0.1,
        )
        try:
            job = functools.partial(_tagged_in_store_worker, "bound")
            answer: tuple[str, str | None] = (await pool.run(job, read=False)).value
        finally:
            await pool.close()
        return answer

    tag, job_now = asyncio.run(run())
    assert tag == "bound"
    assert job_now is not None and job_now.endswith("_tagged_in_store_worker")


def test_a_job_is_named_by_its_function_whatever_wraps_it() -> None:
    assert job_name(_reported).endswith("_reported")
    assert job_name(functools.partial(functools.partial(_reported, 1.0))).endswith("_reported")

    class _Called:
        def __call__(self) -> None:
            return None

    assert job_name(_Called()).endswith("_Called")
