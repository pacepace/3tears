"""A shared Arrow worker's private memory sampler (``_PrivatePeak``) reads ``/proc/self/status`` while a job runs, on a
thread of the worker: it must not count in what the job allocated (``JobCost.allocated_bytes``), which ``tracemalloc``
measures across every thread of the worker; and the parse it reads the file with."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from threetears.core.process_memory import rss_anon_kib
from threetears.core.shared_arrow import JobContext, SharedArrowPool, SharedArrowStore

_KIB = 1 << 10

#: what a job that does nothing may report allocated: the harness's own objects, about 1,450 bytes
_HARNESS_BOUND = 4 * _KIB

#: a status file's text as Linux writes it, cut short: ``RssAnon`` among its neighbours, tab then spaces before it
_STATUS = (
    b"Name:\tpython\nUmask:\t0022\nState:\tS (sleeping)\nPid:\t4242\n"
    b"VmRSS:\t  128704 kB\nRssAnon:\t  125684 kB\nRssFile:\t    3020 kB\nRssShmem:\t       0 kB\n"
)

#: how long the idle job waits: ten of the sampler's 20 ms periods, so samples land inside it on any host
_IDLE_SECONDS = 0.2


def idles(context: JobContext, seconds: float) -> int:
    """allocate nothing and wait ``seconds`` on the clock; the worker's process id."""
    time.sleep(seconds)
    return os.getpid()


@pytest.mark.skipif(
    not os.path.exists("/proc/self/status"),
    reason="no /proc/self/status: the worker runs no private memory sampler here, so there is nothing to measure",
)
async def test_the_private_memory_sampler_allocates_nothing_inside_a_traced_job(tmp_path: Path) -> None:
    """Flips if the sampler's reads of ``/proc/self/status`` allocate on the Python heap while a job runs: a text-mode
    ``open`` makes a 131,072-byte read buffer (``io.DEFAULT_BUFFER_SIZE`` on Python 3.14), and a job that took longer
    than one sample period (20 ms) reported it as its own (213,548 bytes against a 200,896 bound for a 147,606-byte
    job on a loaded Linux host). The job here waits on the clock on purpose: the wait is what lets about ten samples
    land inside it. It allocates nothing itself, so what it reports past an instant job on the same worker is the
    sampler's, held under 1 KiB; the instant job is the harness's own (about 1,450 bytes, measured with no sampler on
    macOS), held under 4 KiB so a sample landing in it fails too."""
    pool = SharedArrowPool(
        SharedArrowStore(tmp_path / "shm", max_bytes=16 << 20),
        workers=1,
        private_bytes=1 << 40,
        name="private-peak",
        trace_allocations=True,
    )
    try:
        await pool.run(idles, 0.0, read=False)
        instant = await pool.run(idles, 0.0, read=False)
        idle = await pool.run(idles, _IDLE_SECONDS, read=False)
    finally:
        await pool.close()

    assert idle.cost.wall_seconds >= _IDLE_SECONDS, idle.cost
    assert instant.cost.allocated_bytes is not None and instant.cost.allocated_bytes < _HARNESS_BOUND, instant.cost
    assert idle.cost.allocated_bytes is not None, idle.cost
    assert idle.cost.allocated_bytes - instant.cost.allocated_bytes < _KIB, (instant.cost, idle.cost)


def test_the_parse_reads_rss_anon_where_it_lies() -> None:
    """Flips if the in-place parse misreads the field: its KiB, never a neighbour's, from a buffer longer than what
    was read (the rest of it a past read's bytes)."""
    buffer = bytearray(_STATUS) + b"RssAnon:\t 999 kB\n"
    assert rss_anon_kib(buffer, len(_STATUS)) == 125684
    assert rss_anon_kib(b"RssAnon:0 kB\n", 13) == 0


def test_the_parse_finds_nothing_where_the_field_is_absent() -> None:
    """Flips if a status file with no ``RssAnon`` (a kernel before 4.5), or none in what was read, gives a figure."""
    without = _STATUS.replace(b"RssAnon:", b"RssAnox:")
    assert rss_anon_kib(without, len(without)) is None
    assert rss_anon_kib(_STATUS, _STATUS.index(b"RssAnon:")) is None
    assert rss_anon_kib(b"", 0) is None


def test_the_parse_gives_nothing_for_a_field_cut_at_the_buffer_s_edge() -> None:
    """Flips if a field cut by the end of what was read gives a figure: its name cut, or its digits running to the
    edge (more may follow past it, so they are no figure), or nothing after its name."""
    at = _STATUS.index(b"RssAnon:")
    digits_end = _STATUS.index(b" kB", at)
    assert rss_anon_kib(_STATUS, at + 4) is None
    assert rss_anon_kib(_STATUS, at + len(b"RssAnon:")) is None
    assert rss_anon_kib(_STATUS, digits_end - 2) is None
    assert rss_anon_kib(_STATUS, digits_end) is None
    assert rss_anon_kib(_STATUS, digits_end + 1) == 125684
