"""how late a test's event loop runs past what the host's own idle loop was late at the same moments.

A loop-timing test bounds how long work beside the event loop (threads, a worker process) holds it. A ticker on the
loop measures that hold plus every delay the host itself put on the loop's thread: the scheduler, other processes,
other test batches on a shared runner (GitHub's 4-vCPU runner, a testament pool host). The second part is no property
of the code, and a fixed bound over both fails on a loaded host.

So the host's idle loop ticks beside the test in a process of its own for the whole measurement
(:class:`HostTicker`): a 1 ms ticker with nothing else to do, on the same clock. Whatever makes it late makes any loop
on the host late at that moment; what makes only the test's loop late is the test's own process.
:func:`added_lateness` counts, of each of the test loop's ticks, only the lateness no host tick shared at the same
moment, so a load spike credits exactly the time it overlapped and never hides a stall before or after it.

A measurement is trusted only when the host's idle loop itself stayed within a declared limit over the window
(:func:`trusted`): a host too busy to run an idle loop on time is too busy to say anything about the code's loop. A
measured path that runs on several threads (DuckDB's) needs more than one free core, and a many-core host can be busy
enough to stretch it while a 1 ms idle loop stays punctual (a real-size serving read went 2.0x on a 10-core host at
load ~9, its idle loop on time). So such a measurement also names its threads, and before and after it a fixed spin
off the interpreter lock (:func:`_cpu_crowding`) runs on that many threads at once (held to the performance cores),
after a warm-up, against the fastest this host has ever run it on that many -- a record kept per host and spin shape
under the user's cache dir, and this session's first take, the lower of the two. With that many cores free it takes
about as long; when fewer are
free its threads wait their turn, and past :data:`_CPU_MAY_BE_CROWDED` the window is untrusted. A host with no record
whose idle loop was late over the session's first take has no reference, and nothing in that session is trusted. A
window in which the test's process waited on the disk for its own pages -- a major page fault, a page the host had
dropped from memory read back -- is untrusted as well (:func:`_disk_waits`). An
untrusted measurement is never a pass and never a skip: it is retaken, a bounded number of times
(:data:`MEASURE_ATTEMPTS`), and when no window is trusted the test fails with :class:`CouldNotMeasure` ("could not
measure: the host's idle loop ran X ms late"), which says the host, not the code, was late. A trusted measurement
over the budget is a real red.

Usage:

.. code-block:: python

    async def measure():
        with HostTicker() as host:
            ticks = await ticks_while(run_the_work)
        return ticks, host.ticks

    ticks, host = await trusted(measure, lambda measured: measured, host_may_be_late=BUDGET)
    assert added_lateness(ticks, host) < BUDGET
"""

from __future__ import annotations

import array
import asyncio
import bisect
import ctypes
import ctypes.util
import functools
import hashlib
import itertools
import json
import math
import os
import platform
import resource
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Final, TypeVar

from threetears.core.testing._asyncio_internals import timed_handles
from threetears.observe import BuildOnce

__all__ = [
    "MEASURE_ATTEMPTS",
    "CouldNotMeasure",
    "Gap",
    "HostTicker",
    "Tick",
    "TimesApart",
    "added_lateness",
    "cpu_gaps_while",
    "hold_the_loop",
    "host_lateness",
    "latest",
    "longest_hold",
    "quietly",
    "ticks_while",
    "trusted",
    "turn_holds",
]

_Measured = TypeVar("_Measured")

#: how many times a measurement the host was too busy for is taken before the test fails as unmeasurable: enough for a
#: passing burst of load (another batch's import, a GC of a neighbour) to end, few enough that a host busy for the
#: whole run fails in a bounded time
MEASURE_ATTEMPTS: Final[int] = 3

#: the most a spin on a measured path's threads at once may take over the host's fastest spin on as many for the window
#: to be trusted: about as long with that many cores free; half again as long means some of them waited for a core
_CPU_MAY_BE_CROWDED: Final[float] = 1.5

#: the most the host's idle loop may be late over a session's first spin for it to stand as the reference on a host
#: with no record yet
_REFERENCE_HOST_MAY_BE_LATE: Final[float] = 0.020

#: the block the CPU spin hashes: hashing a block this size lets go of the interpreter lock, so the spin's threads run
#: at once wherever cores are free
_SPIN_BLOCK: Final[bytes] = bytes(1 << 20)

#: how many blocks each thread hashes, unmeasured, before the measured spins: long enough that cores idle a moment
#: before (clocked down, or the threads first placed on slow cores) have reached their top clock. Measured 2026-12-12
#: on an Apple M4 (4 performance + 6 efficiency cores, AC power), 2 threads 0.2 s apart on an idle interpreter: a
#: round took ~1.0 ms at the start of a probe, ~0.43 ms after 50 ms of spinning and ~0.32 ms (the top clock) only after
#: ~105 ms. The old probe (no warm-up, 3 spins of 4 rounds, ~10 ms) read every such start as crowded: 40 probes against
#: the fastest the same spin ran on warm cores, median 2.07x, p90 2.12x, max 2.17x, all 40 past 1.50x (1 thread:
#: median 2.08x, p90 2.24x, 37 of 40 past). 250 rounds (~110 ms from an idle start) then 8 spins of 4: 2 threads,
#: four runs of 40-50, median 1.02-1.15x, p90 1.04-1.25x, max 1.12-1.26x; 1 thread median 1.01x, p90 1.02x, max
#: 1.08x; 4 threads (every performance core, so the OS's own work shares them) median 1.06x, p90 1.22x, max 1.30x;
#: none past 1.50x. 220 rounds left a max of 1.32x on 2 threads, 120 a median of 1.27x. A probe costs ~110-120 ms
#: (it cost ~6-10 ms), taken before and after each measured window
_SPIN_WARM_ROUNDS: Final[int] = 250

#: how many blocks each thread hashes in one measured spin (~1.3 ms on that M4's warm cores)
_SPIN_ROUNDS: Final[int] = 4

#: how many measured spins a probe takes back to back after its warm-up; its fastest is kept (8, not 3: on every
#: performance core at once the fastest of 8 absorbs a moment of the OS's own work, p90 1.34x with 3 against 1.22x)
_SPIN_TAKES: Final[int] = 8

#: the probe's shape, part of the host record's key: a record is the fastest of one shape, and a probe of another
#: shape (a warm-up, more takes, other rounds) compared with it reads a different spin, so it is never read again
#: (the record of the old shape, set on cores already warm, read an idle machine 1.5-2.2x crowded)
_SPIN_SHAPE: Final[str] = f"sha256-1MiB-warm{_SPIN_WARM_ROUNDS}-{_SPIN_TAKES}x{_SPIN_ROUNDS}"

#: the most major page faults the test's process may take over a window for it to be trusted: none. A major fault is
#: a page the host dropped from memory (a library's code, a mapped file) read back from disk while a thread of the
#: process waits; whichever thread holds the interpreter lock then holds the loop for the disk's time, not the code's.
#: Measured 2026-11-16 on a host swapping 6.3 of 7 GB (Docker's VM holding ~9 GB): the first save_arrow of a process
#: took 68 major faults and held the loop 4.1 ms; each of the next 399 took none and held it 0.6-1.5 ms; a whole
#: loop_timing session read that first save_arrow at 8.9 ms against a 5 ms bound. A fault a test meant to measure
#: would fault in every attempt and fail as unmeasurable, never pass: no timing test here reads cold pages on purpose
_DISK_WAITS_ALLOWED: Final[int] = 0

#: one tick of a ticker: when it asked to sleep and when it woke, on ``time.perf_counter`` (the host's monotonic clock,
#: one clock for every process on the host)
Tick = tuple[float, float]

#: what each of the host's idle ticks asks to sleep
_HOST_TICK_SECONDS = 0.001

#: the host's idle loop, run beside the test in a process of its own: a 1 ms ticker on an event loop with nothing else
#: to do, recording every tick on the same clock, until its stdin closes
_HOST_TICKER = """
import array, asyncio, sys, time

async def main():
    ticks = array.array("d")
    stop = asyncio.Event()
    asyncio.get_running_loop().add_reader(sys.stdin.fileno(), stop.set)
    announced = False
    while not stop.is_set():
        asked = time.perf_counter()
        await asyncio.sleep(0.001)
        ticks.append(asked)
        ticks.append(time.perf_counter())
        if not announced:
            # Said only once a tick is recorded: every moment after the caller hears it has a host tick under it.
            sys.stdout.write("ticking\\n")
            sys.stdout.flush()
            announced = True
    sys.stdout.buffer.write(ticks.tobytes())
    sys.stdout.flush()

asyncio.run(main())
"""


class TimesApart:
    """the gate a measurement whose verdict rests on the host passes as it starts: :func:`turn_holds`,
    :func:`cpu_gaps_while`, and :func:`~threetears.core.testing.calibrate.best_seconds`,
    :func:`~threetears.core.testing.calibrate.bare_loop_lateness_beside`,
    :func:`~threetears.core.testing.calibrate.best_cpu_seconds` and
    :func:`~threetears.core.testing.calibrate.best_tree_cpu_interleaved` on a real clock.

    Open by default, so a suite that does not run its timing tests apart times as it always has. A suite that does
    (3tears' ``tests/timing_suite.py``, which also refuses a :class:`HostTicker`) sets :attr:`refusal` for every test
    not marked to run apart: :meth:`check` then calls it with what was about to time, and it fails the test.

    Why CPU time needs it too. A CPU clock does not count the time a process waits for a core, but an oversubscribed
    host still stretches the CPU the same work spends (caches and cores shared with other batches, a slower core):
    the same work took 1.4-3x the CPU seconds on the pool's busiest runners as on its quiet ones (brooks-5950x,
    brooks-nas, 2026-11-26), so a 10 ms turn bound passed or failed by runner.
    """

    #: what a measurement started outside the timing suite calls, given what it is; None while the gate is open
    refusal: Callable[[str], None] | None = None

    @classmethod
    def check(cls, what: str) -> None:
        """pass the gate, or be refused by :attr:`refusal`.

        :param what: the measurement about to start, as a refusal names it (``turn_holds()``)
        :ptype what: str
        :return: nothing
        :rtype: None
        """
        refusal = cls.refusal
        if refusal is not None:
            refusal(what)


class HostTicker:
    """the host's idle loop ticking in a process of its own while the block runs; its ticks in :attr:`ticks` after.

    :ivar ticks: every tick of the host's idle loop over the block, in order (empty until the block ends)
    """

    def __init__(self) -> None:
        self.ticks: list[Tick] = []
        self._process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> HostTicker:
        process = subprocess.Popen([sys.executable, "-c", _HOST_TICKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self._process = process
        assert process.stdout is not None
        assert process.stdout.readline() == b"ticking\n"
        return self

    def __exit__(self, *exc: object) -> None:
        process = self._process
        assert process is not None and process.stdin is not None and process.stdout is not None
        process.stdin.close()
        recorded = array.array("d")
        recorded.frombytes(process.stdout.read())
        process.wait(timeout=10)
        self.ticks = list(zip(recorded[0::2], recorded[1::2], strict=True))


async def ticks_while(work: Callable[[], Awaitable[Any]], *, every: float = _HOST_TICK_SECONDS) -> list[Tick]:
    """every tick of a ticker on the running loop while ``work()`` ran.

    :param work: what to run on the loop (awaited once)
    :ptype work: Callable[[], Awaitable[Any]]
    :param every: what each tick asks to sleep
    :ptype every: float
    :return: the ticks, in order
    :rtype: list[Tick]
    """
    ticks: list[Tick] = []
    stop = asyncio.Event()

    async def ticker() -> None:
        while not stop.is_set():
            asked = time.perf_counter()
            await asyncio.sleep(every)
            ticks.append((asked, time.perf_counter()))

    ticking = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    ticks.clear()
    try:
        await work()
    finally:
        stop.set()
        await ticking
    return ticks


def latest(ticks: list[Tick], *, every: float = _HOST_TICK_SECONDS) -> float:
    """the latest any of ``ticks`` woke past the ``every`` it asked for, in seconds (0 for none).

    :param ticks: a ticker's ticks
    :ptype ticks: list[Tick]
    :param every: what each tick asked to sleep
    :ptype every: float
    :return: the worst lateness
    :rtype: float
    """
    return max((woke - asked - every for asked, woke in ticks), default=0.0)


def added_lateness(ticks: list[Tick], host: list[Tick], *, every: float = _HOST_TICK_SECONDS) -> float:
    """the most any of ``ticks`` was late while the host's idle loop was not, in seconds.

    A tick is late from the ``every`` it asked for until it woke; the host's ticks are late over the same kind of
    span. Only the part of a tick's lateness that no host tick was late for at the same moment counts: a load spike
    credits exactly the time it overlapped, never a stall before or after it.

    :param ticks: the test loop's ticks while the work ran
    :ptype ticks: list[Tick]
    :param host: the host loop's ticks over the whole run, in order (:attr:`HostTicker.ticks`)
    :ptype host: list[Tick]
    :param every: what each of ``ticks`` asked to sleep
    :ptype every: float
    :return: the worst lateness the host loop does not share
    :rtype: float
    :raises AssertionError: when a tick falls outside the host loop's ticking (no baseline at that moment)
    """
    # the host's late spans, in order and apart (each inside its own tick, the ticks one after another): a tick's shared
    # lateness is the spans it overlaps, found by bisection and summed by prefix, never a walk of every span a tick (a
    # walk each held the loop 0.8 s over a let-go's ticks: the loop-stall guard)
    late_spans = [(asked + _HOST_TICK_SECONDS, woke) for asked, woke in host if woke - asked > _HOST_TICK_SECONDS]
    begins = [begin for begin, _ in late_spans]
    ends = [end for _, end in late_spans]
    summed = list(itertools.accumulate((end - begin for begin, end in late_spans), initial=0.0))
    worst = 0.0
    for asked, woke in ticks:
        assert host and host[0][0] <= asked and woke <= host[-1][1], (
            f"no host baseline at {asked:.4f}-{woke:.4f}: the host loop ticked "
            f"{host[0][0] if host else None}-{host[-1][1] if host else None}"
        )
        start = asked + every
        if woke <= start:
            continue
        # the spans ending after the tick's lateness starts and beginning before it ends
        first, last = bisect.bisect_right(ends, start), bisect.bisect_left(begins, woke)
        shared = 0.0
        if first < last:
            shared = summed[last] - summed[first] - max(0.0, start - begins[first]) - max(0.0, ends[last - 1] - woke)
        worst = max(worst, woke - start - shared)
    return worst


def hold_the_loop(seconds: float) -> None:
    """hold the loop (and the interpreter lock) for ``seconds`` without a turn: a red case's planted block.

    :param seconds: how long to hold it
    :ptype seconds: float
    """
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        pass


def _spin(rounds: int) -> None:
    for _ in range(rounds):
        hashlib.sha256(_SPIN_BLOCK).digest()


def _spun(threads: int, rounds: int) -> float:
    """the seconds ``threads`` threads take to each hash ``rounds`` blocks, all at once."""
    running = [threading.Thread(target=_spin, args=(rounds,)) for _ in range(threads)]
    began = time.perf_counter()
    for thread in running:
        thread.start()
    for thread in running:
        thread.join()
    return time.perf_counter() - began


def _cpu_crowding(threads: int, probe: Callable[[int], float]) -> float:
    """how much longer a fixed spin takes on ``threads`` threads at once now than the fastest this host has ever run it
    on that many: about 1 with that many cores free, more as fewer are.

    The spin hashes a block off the interpreter lock (:data:`_SPIN_BLOCK`), so its threads run at once wherever cores
    are free; after an unmeasured warm-up (:data:`_SPIN_WARM_ROUNDS`: cores idle a moment before start slow) it is
    taken :data:`_SPIN_TAKES` times and its fastest kept. ``threads`` is held to the host's performance
    cores (:func:`_spin_threads`), so a host of fast and slow cores is compared on its fast ones alone. The reference is
    the lower of this session's first take and the host's record (:func:`_reference`), so a session busy from start to
    finish cannot calibrate itself busy; a faster take lowers the record. With no record and a first take the host's
    idle loop was late for, there is no reference: the answer is infinite, and nothing in the session is trusted.

    :param threads: the threads the measured path runs on
    :ptype threads: int
    :param probe: takes the spin on as many threads at once, in seconds (:func:`_taken` on a real host)
    :ptype probe: Callable[[int], float]
    :return: the spin's seconds now over the reference's
    :rtype: float
    """
    threads = _spin_threads(threads)
    reference = _reference(threads, probe)
    if math.isinf(reference):
        # no quiet reference: nothing this session takes is recorded (a busy take must never become the host's)
        return math.inf
    now = probe(threads)
    _record(threads, now)
    return now / reference


def _spin_threads(threads: int) -> int:
    """the threads a spin for a path on ``threads`` runs on: no more than the host's performance cores.

    :param threads: the threads the path runs on
    :ptype threads: int
    :return: the spin's threads
    :rtype: int
    """
    return max(1, min(threads, _performance_cores()))


def _taken(threads: int, spun: Callable[[int, int], float] = _spun) -> float:
    """the fastest of :data:`_SPIN_TAKES` spins on ``threads`` threads at once, taken back to back after an unmeasured
    warm-up of :data:`_SPIN_WARM_ROUNDS` on as many (cores idle a moment before start slow: the warm-up's why).

    :param threads: the threads to spin on
    :ptype threads: int
    :param spun: runs ``rounds`` on that many threads at once and answers its seconds (:func:`_spun` unless a test
        scripts the cores)
    :ptype spun: Callable[[int, int], float]
    :return: the fastest measured spin's seconds
    :rtype: float
    """
    spun(threads, _SPIN_WARM_ROUNDS)
    return min(spun(threads, _SPIN_ROUNDS) for _ in range(_SPIN_TAKES))


def _usable_cores() -> int:
    """the cores this process may run on."""
    counted = getattr(os, "process_cpu_count", os.cpu_count)()
    return counted or 1


def _performance_cores() -> int:
    """the host's performance cores: Apple silicon's perflevel0 (its efficiency cores are slower, and a spin across
    both would read crowded on an idle host); every usable core elsewhere."""
    if sys.platform == "darwin":
        answered = _sysctl("hw.perflevel0.logicalcpu")
        if answered.isdigit():
            return max(1, min(int(answered), _usable_cores()))
    return _usable_cores()


@functools.cache
def _sysctl(name: str) -> str:
    """a macOS sysctl value as text, or "" when there is none; read once a process (a host's cores and model do not
    change under it).

    Read through the C library, never by running ``sysctl``: the quiet check runs on the event loop of the test it
    guards, and starting a process from a large one held that loop 0.3-1.2 s (2026-11-29: the reports speed
    scoreboard's own stall check failed on this call, at its 0.25 s limit, so the stage it guarded was never timed).

    :param name: the value's name, e.g. ``hw.perflevel0.logicalcpu``
    :ptype name: str
    :return: the value: a string value as it is, an integer one in decimal; "" when the host has none
    :rtype: str
    """
    answer = ""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        size = ctypes.c_size_t(0)
        key = name.encode()
        if libc.sysctlbyname(key, None, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0 and size.value > 0:
            held = ctypes.create_string_buffer(size.value)
            if libc.sysctlbyname(key, held, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
                raw = held.raw[: size.value]
                # an integer value is 4 or 8 bytes of the host's byte order; a string ends in a NUL
                if name.endswith("_string") or len(raw) not in (4, 8):
                    answer = raw.split(b"\0", 1)[0].decode(errors="replace").strip()
                else:
                    answer = f"{int.from_bytes(raw, sys.byteorder)}"
    # NOSILENT: no C library to ask, or no such call in it (not macOS): the host has no such value, which is ""
    except OSError, AttributeError, TypeError:
        answer = ""
    return answer


def _cpu_model() -> str:
    """the host's CPU model, as its OS names it."""
    if sys.platform == "darwin":
        named = _sysctl("machdep.cpu.brand_string")
        if named:
            return named
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as cpuinfo:
            for line in cpuinfo:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:  # NOSILENT: no /proc/cpuinfo (macOS, a sandbox): the platform's own names below are the model
        pass
    return f"{platform.machine()} {platform.processor()}".strip()


def _record_path() -> Path:
    """the per-host record of the fastest spins, in the user's cache dir (never the repo)."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "threetears" / "cpu-spin-reference.json"


def _record_key(threads: int) -> str:
    # the spin's shape is in the key (:data:`_SPIN_SHAPE`): a record of another shape is never compared with this one
    return f"{socket.gethostname()}|{_cpu_model()}|{threads}|{_SPIN_SHAPE}"


def _stored(threads: int) -> float | None:
    """the host's fastest recorded spin on ``threads`` threads, or None."""
    try:
        held = json.loads(_record_path().read_text(encoding="utf-8"))
    except OSError, ValueError:  # NOSILENT: no record yet (or a torn one) is "no record": the session's take stands
        return None
    value = held.get(_record_key(threads)) if isinstance(held, dict) else None
    return float(value) if isinstance(value, (int, float)) and value > 0 else None


def _record(threads: int, seconds: float) -> None:
    """lower the host's record for ``threads`` to ``seconds`` when it is faster (written whole, by rename)."""
    stored = _stored(threads)
    if stored is not None and stored <= seconds:
        return
    path = _record_path()
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        held = {}
    if not isinstance(held, dict):
        held = {}
    held[_record_key(threads)] = seconds
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(f".{os.getpid()}.tmp")
    scratch.write_text(json.dumps(held, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(scratch, path)


#: this session's reference per probe and spin thread count: its first take, or None when no reference could be had;
#: taken once per probe and thread count, however many measurements ask first
_SESSION: Final[BuildOnce[tuple[Callable[[int], float], int], float | None]] = BuildOnce()


def _reference(threads: int, probe: Callable[[int], float]) -> float:
    """the spin on ``threads`` threads a window is compared with: the lower of this session's first take and the
    host's record. A host with no record trusts the first take only when its idle loop was on time over it; else the
    session has no reference (infinite: nothing compares under it)."""
    session = _SESSION.get((probe, threads), lambda: _first_take(threads, probe))
    stored = _stored(threads)
    if session is None:
        return stored if stored is not None else math.inf
    return session if stored is None else min(session, stored)


def _first_take(threads: int, probe: Callable[[int], float]) -> float | None:
    """this session's first spin on ``threads`` threads, recorded as the host's when the idle loop was on time over it
    or the host has a record; None when the host has no record and was busy (a busy take never becomes the host's).

    :param threads: the spin's threads
    :ptype threads: int
    :param probe: takes the spin
    :ptype probe: Callable[[int], float]
    :return: the session's reference, or None
    :rtype: float | None
    """
    stored = _stored(threads)
    with HostTicker() as host:
        began = time.perf_counter()
        first = probe(threads)
        ended = time.perf_counter()
    quiet = host_lateness(host.ticks, [(began, ended)]) <= _REFERENCE_HOST_MAY_BE_LATE
    if stored is None and not quiet:
        return None
    _record(threads, first)
    return first if stored is None else min(first, stored)


class CouldNotMeasure(AssertionError):
    """the host's own idle loop ran later than a measurement can be trusted at, in every attempt: the host, not the code,
    was late. Never a pass, never a skip."""


def host_lateness(host: list[Tick], ticks: list[Tick]) -> float:
    """the latest the host's idle loop woke past its 1 ms over the span ``ticks`` cover, in seconds (0 for none).

    :param host: the host loop's ticks (:attr:`HostTicker.ticks`)
    :ptype host: list[Tick]
    :param ticks: the test loop's ticks; their first ask to their last wake is the measured window
    :ptype ticks: list[Tick]
    :return: the host's worst lateness inside the window
    :rtype: float
    """
    if not ticks:
        return 0.0
    began, ended = ticks[0][0], ticks[-1][1]
    return latest([(asked, woke) for asked, woke in host if woke >= began and asked <= ended])


async def trusted(
    measure: Callable[[], Awaitable[_Measured]],
    window: Callable[[_Measured], tuple[list[Tick], list[Tick]]],
    *,
    host_may_be_late: float,
    attempts: int = MEASURE_ATTEMPTS,
    threads: int | None = None,
    cpu_may_be_crowded: float = _CPU_MAY_BE_CROWDED,
    probe: Callable[[int], float] = _taken,
    disk_waits: Callable[[], int] | None = None,
) -> _Measured:
    """the first of up to ``attempts`` measurements over which the host's idle loop was late by at most
    ``host_may_be_late`` (and, for a path on ``threads`` threads, its cores were free before and after it), and over
    which the process waited on the disk for none of its pages (:data:`_DISK_WAITS_ALLOWED`).

    :param measure: takes one measurement (runs the work with a :class:`HostTicker` beside it)
    :ptype measure: Callable[[], Awaitable[_Measured]]
    :param window: the measurement's ``(test loop ticks, host loop ticks)``
    :ptype window: Callable[[_Measured], tuple[list[Tick], list[Tick]]]
    :param host_may_be_late: the most the host's idle loop may be late for the measurement to say anything about the
        code: a test passes its own budget, so a host as late as the code may be leaves nothing to judge
    :ptype host_may_be_late: float
    :param attempts: how many measurements to take at most
    :ptype attempts: int
    :param threads: the threads the measured path runs on, when more than the loop's own: the window is then trusted
        only when :func:`_cpu_crowding` on that many threads, before and after it, is at most ``cpu_may_be_crowded``
    :ptype threads: int | None
    :param cpu_may_be_crowded: the most :func:`_cpu_crowding` may be
    :ptype cpu_may_be_crowded: float
    :param probe: takes a fixed spin on as many threads at once and answers its seconds: the host's own spin
        (:func:`_taken`) unless a test scripts one; each probe has its own session reference, and every probe's takes
        lower the host's record
    :ptype probe: Callable[[int], float]
    :param disk_waits: the process's major page faults so far, read before and after each measurement: the process's own
        (:func:`_disk_waits`) unless a test scripts them
    :ptype disk_waits: Callable[[], int] | None
    :return: the trusted measurement
    :rtype: _Measured
    :raises CouldNotMeasure: when the host was too late, or its cores too crowded, in every attempt
    """
    faults = _disk_waits if disk_waits is None else disk_waits
    seen: list[str] = []
    for _ in range(attempts):
        before = await _crowding_off_the_loop(threads, probe)
        waits = faults()
        measured = await measure()
        waited = faults() - waits
        after = await _crowding_off_the_loop(threads, probe)
        ticks, host = window(measured)
        verdict = _untrusted(
            host_lateness(host, ticks), (before, after), host_may_be_late, cpu_may_be_crowded, disk_waits=waited
        )
        if verdict is None:
            return measured
        seen.append(verdict)
    raise _could_not_measure(seen, attempts)


def quietly(
    measure: Callable[[], _Measured],
    *,
    host_may_be_late: float,
    attempts: int = MEASURE_ATTEMPTS,
    threads: int | None = None,
    cpu_may_be_crowded: float = _CPU_MAY_BE_CROWDED,
    probe: Callable[[int], float] = _taken,
    disk_waits: Callable[[], int] | None = None,
) -> _Measured:
    """the first of up to ``attempts`` runs of ``measure()`` over which the host's idle loop, ticking beside it in a
    process of its own (:class:`HostTicker`), was late by at most ``host_may_be_late``, and the process waited on the
    disk for none of its pages: :func:`trusted` for a
    measurement that is no loop's ticks -- a duration, or two timed side by side for a speed ratio -- whose window is
    the whole call.

    A host too busy to run an idle loop on time stretches whatever a test times there, and stretches the two sides
    of a ratio unevenly; such a run says nothing about the code. It is retaken, and when no run is trusted the test
    fails with :class:`CouldNotMeasure`, never a pass and never a skip.

    :param measure: takes one measurement, in full (a ratio: both sides)
    :ptype measure: Callable[[], _Measured]
    :param host_may_be_late: the most the host's idle loop may be late over the call
    :ptype host_may_be_late: float
    :param attempts: how many measurements to take at most
    :ptype attempts: int
    :param threads: the threads the measured path runs on, as :func:`trusted` takes them
    :ptype threads: int | None
    :param cpu_may_be_crowded: the most :func:`_cpu_crowding` may be
    :ptype cpu_may_be_crowded: float
    :param probe: the spin crowding is judged by, as :func:`trusted` takes it
    :ptype probe: Callable[[int], float]
    :param disk_waits: the major page faults counted, as :func:`trusted` takes them
    :ptype disk_waits: Callable[[], int] | None
    :return: the trusted measurement
    :rtype: _Measured
    :raises CouldNotMeasure: when the host was too late, or its cores too crowded, in every attempt
    """
    faults = _disk_waits if disk_waits is None else disk_waits
    seen: list[str] = []
    for _ in range(attempts):
        before = _crowding(threads, probe)
        with HostTicker() as host:
            began = time.perf_counter()
            waits = faults()
            measured = measure()
            waited = faults() - waits
            ended = time.perf_counter()
        after = _crowding(threads, probe)
        late = host_lateness(host.ticks, [(began, ended)])
        verdict = _untrusted(late, (before, after), host_may_be_late, cpu_may_be_crowded, disk_waits=waited)
        if verdict is None:
            return measured
        seen.append(verdict)
    raise _could_not_measure(seen, attempts)


def _crowding(threads: int | None, probe: Callable[[int], float]) -> float | None:
    """:func:`_cpu_crowding` on ``threads`` threads; None when the measurement names none (a loop's ticks alone)."""
    return None if threads is None else _cpu_crowding(threads, probe)


async def _crowding_off_the_loop(threads: int | None, probe: Callable[[int], float]) -> float | None:
    """:func:`_crowding` for :func:`trusted`, taken on a thread while the test's loop waits.

    The probe starts its spin threads and joins them, reads and writes the host's record, and on a session's first
    take starts the host's idle-loop process (:func:`_first_take`): 0.12-0.28 s of wall on an Apple M-series laptop,
    and on the pool's slowest timing host 0.17-0.22 s of the loop thread's own CPU in :func:`_spun` with a planted
    spin beside it, which held the test's loop in one turn past the loop-stall guard's 0.25 s (2026-12-14 and
    2026-12-17, brooks-nas). It measures the host's cores, never the loop, so it is the same answer from any thread.

    :param threads: the threads the measured path runs on, or None
    :ptype threads: int | None
    :param probe: takes the spin (:func:`_taken` on a real host)
    :ptype probe: Callable[[int], float]
    :return: the crowding, or None when no threads are named
    :rtype: float | None
    """
    return None if threads is None else await asyncio.to_thread(_cpu_crowding, threads, probe)


def _disk_waits() -> int:
    """the major page faults this process has taken so far, every thread's: each a wait on the disk for a page the host
    had dropped from memory (:data:`_DISK_WAITS_ALLOWED`).

    :return: the count
    :rtype: int
    """
    return resource.getrusage(resource.RUSAGE_SELF).ru_majflt


def _untrusted(
    late: float,
    crowding: tuple[float | None, float | None],
    host_may_be_late: float,
    cpu_may_be_crowded: float,
    *,
    disk_waits: int = 0,
) -> str | None:
    """why a window is untrusted, or None when it is trusted.

    :param late: the host's idle loop's worst lateness over the window
    :ptype late: float
    :param crowding: :func:`_cpu_crowding` before and after it (None when not asked)
    :ptype crowding: tuple[float | None, float | None]
    :param host_may_be_late: the most ``late`` may be
    :ptype host_may_be_late: float
    :param cpu_may_be_crowded: the most either crowding may be
    :ptype cpu_may_be_crowded: float
    :param disk_waits: the major page faults the process took over the window (:func:`_disk_waits`)
    :ptype disk_waits: int
    :return: the reason, or None
    :rtype: str | None
    """
    before, after = crowding
    taken = [side for side in crowding if side is not None]
    # which side was slow, said with both numbers: slow only before the window points at the host (or the test's own
    # earlier work), slow only after it at the window's own leftover work
    slow = [
        side
        for side, crowded in (("before the window", before), ("after it", after))
        if crowded is not None and crowded > cpu_may_be_crowded
    ]
    reason: str | None = None
    if late > host_may_be_late:
        reason = f"the host's idle loop ran {late * 1000:.1f} ms late (past {host_may_be_late * 1000:.1f} ms)"
    elif disk_waits > _DISK_WAITS_ALLOWED:
        reason = f"the process waited on the disk for {disk_waits} pages the host had dropped from memory"
    elif any(math.isinf(side) for side in taken):
        reason = (
            "no quiet reference for the path's threads: this host has no record and was busy at the session's start"
        )
    elif slow:
        reason = (
            f"the path's threads waited for cores {' and '.join(slow)}: a spin on them took "
            f"{_times(before)} the host's fastest before the window and {_times(after)} after it "
            f"(past {cpu_may_be_crowded:.2f}x)"
        )
    return reason


def _times(crowding: float | None) -> str:
    """a crowding as a message says it: ``1.89x``, or ``not taken``."""
    return "not taken" if crowding is None else f"{crowding:.2f}x"


def _could_not_measure(seen: list[str], attempts: int) -> CouldNotMeasure:
    """the failure of a measurement no attempt of which the host was quiet enough for.

    :param seen: why each attempt was untrusted
    :ptype seen: list[str]
    :param attempts: how many were taken
    :ptype attempts: int
    :return: the failure
    :rtype: CouldNotMeasure
    """
    return CouldNotMeasure(f"could not measure: {'; '.join(seen)} (each of {attempts} attempts untrusted)")


#: what each tick of :func:`cpu_gaps_while`'s ticker asks to sleep: short, so the CPU other threads may rightly spend
#: while the loop sleeps (counted in the gap with the rest) stays a small part of any bound on a hold
_GAP_TICK_SECONDS: Final[float] = 0.0005


#: one gap between two ticks of a ticker on the loop: the wall seconds it lasted, and the CPU seconds every thread of
#: the process spent over it
Gap = tuple[float, float]


async def cpu_gaps_while(work: Callable[[], Awaitable[Any]], *, every: float = _GAP_TICK_SECONDS) -> list[Gap]:
    """every gap between two ticks of a ticker on the running loop while ``work()`` ran, with the CPU the whole
    process spent over it.

    For a bound on how long work beside the loop (a worker thread, a step back on the loop) holds it, that a host's
    load cannot move. A ticker's wall lateness (:func:`ticks_while`) counts every delay the OS puts on the loop's
    thread, and on a loaded host the worst is not the code's: a worker preempted while it holds the interpreter lock
    keeps the loop waiting for a whole timeslice of another process (6.7-7.1 ms against a 5 ms bound on the pool's
    laptops and GitHub's runners, issue #1374, with the host's own idle loop on time on another core). The loop is held
    by this process only while a thread of it runs: its own turn, or another thread holding the lock it waits for. Both
    spend CPU for as long as they hold it, and a preempted thread spends none, so the process's CPU over a gap
    (``time.process_time``: every thread's) is the hold the code made, whatever else the host ran.

    It counts more than the hold, never less: the CPU other threads spend while the loop rightly sleeps its ``every``
    (a worker's share between two of its turns, a native pool's work with the lock let go) is in the gap too. It counts
    a hold the loop spends waiting without a CPU (a blocking sleep or read on the loop, a lock another thread holds
    while it waits) as nothing: it bounds CPU work, which is what moving work off the loop moves.

    A bound on the CPU of a turn is a bound on the host as well (an oversubscribed host's cores and caches stretch the
    same work 1.4-3x, :class:`TimesApart`), so it passes :class:`TimesApart` as it starts.

    :param work: what to run on the loop (awaited once)
    :ptype work: Callable[[], Awaitable[Any]]
    :param every: what each tick asks to sleep
    :ptype every: float
    :return: the gaps, in order: ``(wall seconds, CPU seconds)``
    :rtype: list[Gap]
    """
    TimesApart.check("cpu_gaps_while()")
    gaps: list[Gap] = []
    stop = asyncio.Event()

    async def ticker() -> None:
        wall, cpu = time.perf_counter(), time.process_time()
        while not stop.is_set():
            await asyncio.sleep(every)
            woke, spent = time.perf_counter(), time.process_time()
            gaps.append((woke - wall, spent - cpu))
            wall, cpu = woke, spent

    ticking = asyncio.create_task(ticker())
    await asyncio.sleep(0.02)
    gaps.clear()
    try:
        await work()
    finally:
        stop.set()
        await ticking
    return gaps


def longest_hold(gaps: list[Gap]) -> Gap:
    """the gap the process spent the most CPU over (``(0, 0)`` for none): the longest the code held the loop, and the
    wall time that gap lasted on this host.

    :param gaps: a ticker's gaps (:func:`cpu_gaps_while`)
    :ptype gaps: list[Gap]
    :return: ``(wall seconds, CPU seconds)`` of that gap
    :rtype: Gap
    """
    return max(gaps, key=lambda gap: gap[1], default=(0.0, 0.0))


@contextmanager
def turn_holds() -> Iterator[list[tuple[float, str]]]:
    """every turn the event loop runs inside the block, timed on the loop thread's own CPU clock, with what it ran.

    For a bound on how long one turn of a serving process's loop may hold it (CPU work belongs in a worker process):
    each callback the loop runs is one turn, a task's step and a socket's read alike, and its thread's CPU time is
    counted, never the wall clock, so a host's load cannot stretch a turn past its work (as ``test_arrow_copy`` times
    its build's stretches). Asyncio's own loop runs every callback through ``Handle._run``, wrapped for the block
    (:mod:`threetears.core.testing._asyncio_internals`); a loop that runs callbacks elsewhere (uvloop) is not timed.

    A bound on these turns is a bound on the host as well, so it passes :class:`TimesApart` as it starts.

    :return: the turns, as they ran: ``(CPU seconds, the callback's repr)``
    :rtype: Iterator[list[tuple[float, str]]]
    """
    TimesApart.check("turn_holds()")
    held: list[tuple[float, str]] = []
    with timed_handles(lambda seconds, handle: held.append((seconds, repr(handle)[:120]))):
        yield held
