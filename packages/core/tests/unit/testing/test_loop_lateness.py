"""``threetears.core.testing.loop_lateness``: a test loop's lateness counts only where the host's own idle loop, in a
process of its own, was not late at the same moment.

Pure judgements over recorded ticks (no timing), and one short timed run of the host's ticker itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import os
import re
import resource
import socket
import subprocess
import sys
import threading
import time
import inspect
from collections.abc import Awaitable, Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Final, Protocol, cast

import pytest

from threetears.core.testing.loop_lateness import (
    MEASURE_ATTEMPTS,
    CouldNotMeasure,
    HostTicker,
    Tick,
    added_lateness,
    hold_the_loop,
    host_lateness,
    latest,
    quietly,
    ticks_while,
    trusted,
)
from threetears.core.testing import loop_lateness


def test_lateness_the_host_shared_at_the_same_moment_is_not_the_loops() -> None:
    """a tick 20 ms late while the host loop was late over the same span adds nothing."""
    host = [(0.0, 0.001), (0.001, 0.0231), (0.0231, 0.0242)]
    assert added_lateness([(0.002, 0.023)], host) == pytest.approx(0.0, abs=1e-9)


def test_a_load_spike_at_another_moment_credits_none_of_a_stall() -> None:
    """the host loop 30 ms late before a 20 ms stall credits none of it."""
    host = [(0.0, 0.031), *((0.031 + n * 0.001, 0.032 + n * 0.001) for n in range(100))]
    assert added_lateness([(0.050, 0.071)], host) == pytest.approx(0.020, abs=1e-9)


def test_a_spike_overlapping_part_of_a_stall_credits_only_the_overlap() -> None:
    """the host late for 5 ms of a 20 ms stall: 15 ms is the loop's."""
    host = [(n * 0.001, (n + 1) * 0.001) for n in range(4)]
    host += [(0.004, 0.010), *((0.010 + n * 0.001, 0.011 + n * 0.001) for n in range(30))]
    assert added_lateness([(0.004, 0.025)], host) == pytest.approx(0.015, abs=1e-9)


def test_a_tick_asking_longer_is_late_only_past_what_it_asked() -> None:
    """a 2 ms tick that woke 2.5 ms after it asked was 0.5 ms late, with the host idle throughout."""
    host = [(n * 0.001, (n + 1) * 0.001) for n in range(10)]
    assert added_lateness([(0.001, 0.0035)], host, every=0.002) == pytest.approx(0.0005, abs=1e-9)
    assert latest([(0.001, 0.0035)], every=0.002) == pytest.approx(0.0005, abs=1e-9)


def test_a_tick_with_no_host_baseline_at_its_moment_is_refused() -> None:
    """the baseline is taken at the same moments as the loop's ticks, or the judgement refuses to run."""
    with pytest.raises(AssertionError, match="no host baseline"):
        added_lateness([(1.0, 1.002)], [(0.0, 0.001), (0.001, 0.002)])


@pytest.mark.loop_timing
def test_the_host_has_ticked_before_it_says_it_is_ticking() -> None:
    """a caller's first moment after entering already has a host tick under it, however late the ticker's process was
    to start: on a loaded runner a ticker that announced before its first tick left the caller's first ticks with no
    baseline, and the judgement refused them."""
    with HostTicker() as host:
        entered = time.perf_counter()
    assert host.ticks and host.ticks[0][1] <= entered, (host.ticks[:1], entered)


@pytest.mark.loop_timing
async def test_the_host_ticks_through_the_loops_ticks_and_a_planted_block_is_the_loops() -> None:
    """the host's ticker spans the loop's ticks with no gap past a tick, and 30 ms held on the loop is counted as
    the loop's (the host, in its own process, is not late for it)."""
    with HostTicker() as host:
        ticks = await ticks_while(lambda: asyncio.sleep(0.1))
        held = await ticks_while(_held_for(0.03))
    assert host.ticks[0][0] <= ticks[0][0] and held[-1][1] <= host.ticks[-1][1]
    assert all(later[0] - earlier[1] < 0.001 for earlier, later in itertools.pairwise(host.ticks))
    assert added_lateness(held, host.ticks) >= 0.02


def _held_for(seconds: float) -> Callable[[], Awaitable[None]]:
    """a run on the loop that holds it for ``seconds`` between two turns."""

    async def work() -> None:
        await asyncio.sleep(0.01)
        hold_the_loop(seconds)
        await asyncio.sleep(0.01)

    return work


#: a budget the trust tests judge by
_BUDGET = 0.020


def _quiet_host(began: float, ended: float) -> list[Tick]:
    """a host idle loop ticking on time over ``began``-``ended``."""
    count = round((ended - began) / 0.001)
    return [(began + n * 0.001, began + (n + 1) * 0.001) for n in range(count)]


def _busy_host(began: float, ended: float, late: float) -> list[Tick]:
    """a host idle loop on time over the span but for one tick ``late`` past its 1 ms, mid-way."""
    middle = (began + ended) / 2
    return [*_quiet_host(began, middle), (middle, middle + 0.001 + late), *_quiet_host(middle + 0.001 + late, ended)]


def _window(measured: tuple[list[Tick], list[Tick]]) -> tuple[list[Tick], list[Tick]]:
    return measured


def test_the_host_lateness_counts_only_inside_the_measured_window() -> None:
    """the host's idle loop late before the measured window says nothing about it; late inside it, it does."""
    host = [(0.0, 0.051), *_quiet_host(0.051, 0.2)]
    assert host_lateness(host, [(0.1, 0.102), (0.102, 0.104)]) == pytest.approx(0.0, abs=1e-9)
    assert host_lateness(_busy_host(0.0, 0.2, 0.03), [(0.05, 0.15)]) == pytest.approx(0.03, abs=1e-9)


async def test_a_quiet_host_is_measured_once_and_its_measurement_judged(unfaulted: None) -> None:
    """a quiet run: the first measurement is trusted and returned, no retake."""
    taken: list[int] = []

    async def measure() -> tuple[list[Tick], list[Tick]]:
        taken.append(1)
        return [(0.05, 0.052)], _quiet_host(0.0, 0.2)

    assert await trusted(measure, _window, host_may_be_late=_BUDGET) == (
        [(0.05, 0.052)],
        _quiet_host(0.0, 0.2),
    )
    assert len(taken) == 1


async def test_a_busy_host_is_retaken_and_a_quiet_retake_is_judged(unfaulted: None) -> None:
    """a passing burst of host load: the busy measurement is dropped, the next quiet one judged."""
    hosts = iter([_busy_host(0.0, 0.2, 0.05), _quiet_host(0.0, 0.2)])

    async def measure() -> tuple[list[Tick], list[Tick]]:
        return [(0.05, 0.15)], next(hosts)

    _, host = await trusted(measure, _window, host_may_be_late=_BUDGET)
    assert host == _quiet_host(0.0, 0.2)


async def test_a_host_busy_in_every_attempt_could_not_measure_never_a_pass_or_a_red(unfaulted: None) -> None:
    """a host whose idle loop runs 50 ms late in every window: the test fails as unmeasurable, with its own message,
    after a bounded number of measurements; not "the code was late", and never a pass."""
    taken: list[int] = []

    async def measure() -> tuple[list[Tick], list[Tick]]:
        taken.append(1)
        return [(0.05, 0.15)], _busy_host(0.0, 0.2, 0.05)

    with pytest.raises(CouldNotMeasure, match=r"^could not measure: the host's idle loop ran 50\.0 ms late"):
        await trusted(measure, _window, host_may_be_late=_BUDGET)
    assert len(taken) == inspect.signature(trusted).parameters["attempts"].default


def _fault_counts(per_window: Sequence[int]) -> Iterator[int]:
    """the counts a scripted ``disk_waits=`` answers in turn: each window reads the count before and after its
    measurement, so a window's faults are the step between them."""
    return itertools.chain.from_iterable((0, faults) for faults in per_window)


def _disk(per_window: list[int]) -> Callable[[], int]:
    """scripted major page faults for ``disk_waits=``, window by window (:func:`_fault_counts`)."""
    counts = _fault_counts(per_window)
    return lambda: next(counts)


def _no_disk_waits() -> int:
    """the disk-wait reading of a test whose host's ticks are scripted: its process never waits on the disk. A test
    whose host is scripted reads nothing of the real host, whose page faults would mark a window untrusted."""
    return 0


class _Usage:
    """``resource.getrusage``'s answer with its major page faults scripted; every other field is the real one's."""

    def __init__(self, real: Any, faults: int) -> None:
        self._real = real
        self.ru_majflt = faults

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def _faults_read_from(monkeypatch: pytest.MonkeyPatch, reading: Callable[[], int]) -> None:
    """make the process's major page faults, for the rest of the test, what ``reading()`` answers: ``trusted`` and
    ``quietly`` read them through ``resource.getrusage`` on any call that names no ``disk_waits=``, so no call reaches
    the real host's. Patched at that public dependency, never the module's private reader, which
    ``tests/enforcement/test_private_binding.py`` refuses to let a test bind."""
    real = resource.getrusage
    monkeypatch.setattr(resource, "getrusage", lambda who: _Usage(real(who), reading()))


@pytest.fixture
def unfaulted(monkeypatch: pytest.MonkeyPatch) -> None:
    """the process takes no major page fault, for a test whose windows and host ticks are scripted
    (:func:`_no_disk_waits`, read through :func:`_faults_read_from`)."""
    _faults_read_from(monkeypatch, _no_disk_waits)


async def test_a_window_the_process_waited_on_the_disk_in_is_retaken_and_a_clean_retake_judged() -> None:
    """Flips if a loop window over which the process took a major page fault is judged (the first save_arrow of a
    process on a swapping host: 68 faults, 4.1 ms held against ~1 ms warm), or a retake that took none is not."""
    windows = iter([([(0.05, 0.0591)], _quiet_host(0.0, 0.2)), ([(0.05, 0.052)], _quiet_host(0.0, 0.2))])

    async def measure() -> tuple[list[Tick], list[Tick]]:
        return next(windows)

    ticks, _ = await trusted(measure, _window, host_may_be_late=_BUDGET, disk_waits=_disk([68, 0]))
    assert ticks == [(0.05, 0.052)]


async def test_a_process_waiting_on_the_disk_in_every_window_could_not_measure() -> None:
    """Flips if a window with major page faults in every attempt passes or is judged red: it is the host's memory,
    said as such, after a bounded number of attempts."""

    async def measure() -> tuple[list[Tick], list[Tick]]:
        return [(0.05, 0.052)], _quiet_host(0.0, 0.2)

    with pytest.raises(CouldNotMeasure, match=r"^could not measure: the process waited on the disk for 3 pages"):
        await trusted(measure, _window, host_may_be_late=_BUDGET, disk_waits=_disk([3] * MEASURE_ATTEMPTS))


class _ScriptedHost:
    """a :class:`HostTicker` whose idle loop is exactly as late as the script says over each block it ticks beside.

    Its ticks run end to end from the block's start past its end, each asking the host loop's 1 ms and waking ``late``
    past it, so whatever window inside the block is judged, every tick it meets is ``late`` late and no more. Never
    one tick spanning the block: its lateness would then carry the block's own wall time, which a busy host stretches
    (beside 24 CPU burners a scripted 50 ms read 50.1-50.7 ms in 22 of 2,000 runs, 2026-12-23).

    Its process's page faults are scripted too (:meth:`disk_waits`), none unless a test says otherwise: a real fault
    taken while a scripted block runs would mark the window untrusted, a verdict the real host made."""

    script: Iterator[float] = iter(())
    #: the major page fault counts :meth:`disk_waits` answers in turn, then 0 for ever
    faults: Iterator[int] = itertools.repeat(0)
    #: how many times :meth:`disk_waits` was read since the host was scripted
    disk_reads = 0

    def __init__(self) -> None:
        self.ticks: list[Tick] = []

    @staticmethod
    def disk_waits() -> int:
        """the scripted host's process's major page faults so far, as ``resource.getrusage`` answers them while the
        host is scripted (:func:`_faults_read_from`).

        :return: the count
        :rtype: int
        """
        _ScriptedHost.disk_reads += 1
        return next(_ScriptedHost.faults)

    def __enter__(self) -> _ScriptedHost:
        self._began = time.perf_counter()
        return self

    def __exit__(self, *exc: object) -> None:
        ended = time.perf_counter()
        late = next(_ScriptedHost.script)
        asked = self._began
        ticks: list[Tick] = []
        while asked <= ended:
            woke = asked + 0.001 + late
            ticks.append((asked, woke))
            asked = woke
        self.ticks = ticks


class _Script(Protocol):
    """what the ``scripted`` fixture hands a test: the host's lateness block by block, and its page faults window by
    window (none unless given)."""

    def __call__(self, lates: list[float], faults: Sequence[int] = ()) -> None: ...


@pytest.fixture
def scripted(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Script]:
    """script the host's idle loop's lateness over each CPU probe's first take (a session's reference), and its
    process's page faults (:meth:`_ScriptedHost.disk_waits`), which every call that names no ``disk_waits=`` reads
    (:func:`_faults_read_from`)."""

    def script(lates: list[float], faults: Sequence[int] = ()) -> None:
        _ScriptedHost.script = iter(lates)
        _ScriptedHost.faults = itertools.chain(_fault_counts(faults), itertools.repeat(0))

    _ScriptedHost.faults = itertools.repeat(0)
    _ScriptedHost.disk_reads = 0
    monkeypatch.setattr(loop_lateness, "HostTicker", _ScriptedHost)
    _faults_read_from(monkeypatch, _ScriptedHost.disk_waits)
    yield script
    # the patch above keeps the real host's faults out only while the module reads them through resource.getrusage
    assert _ScriptedHost.disk_reads, (
        "the scripted host's page faults were never read: if loop_lateness no longer reads them through "
        "resource.getrusage, this fixture no longer keeps the real host's out"
    )


def test_a_duration_on_a_quiet_host_is_taken_once(scripted: Callable[[list[float]], None]) -> None:
    """Flips if a duration measured on a quiet host is retaken, or not handed back as measured."""
    scripted([0.0])
    taken: list[int] = []

    def measure() -> float:
        taken.append(1)
        return 0.25

    assert quietly(measure, host_may_be_late=_BUDGET) == 0.25
    assert len(taken) == 1


def test_a_duration_on_a_busy_host_is_retaken_and_the_quiet_retake_kept(
    scripted: Callable[[list[float]], None],
) -> None:
    """Flips if a duration the host was busy for is kept (a speed ratio judged on a loaded host), or a quiet retake
    is not."""
    scripted([0.05, 0.0])
    durations = iter([9.0, 0.25])

    assert quietly(lambda: next(durations), host_may_be_late=_BUDGET) == 0.25


def test_a_duration_the_host_was_busy_for_every_time_could_not_measure(scripted: Callable[[list[float]], None]) -> None:
    """Flips if a duration timed on a host busy in every attempt passes, is judged, or retakes without bound."""
    scripted([0.05] * MEASURE_ATTEMPTS)
    taken: list[int] = []

    with pytest.raises(CouldNotMeasure, match=r"^could not measure: the host's idle loop ran 50\.0 ms late"):
        quietly(lambda: taken.append(1), host_may_be_late=_BUDGET)
    assert len(taken) == MEASURE_ATTEMPTS


def test_a_duration_on_crowded_cores_is_retaken(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if :func:`quietly` keeps a multi-thread duration whose threads waited for cores (its idle loop on time),
    or does not judge it by the probe it is given."""
    scripted([0.0, 0.0, 0.0])
    probe, _ = spin([0.010, 0.010, 0.024, 0.010, 0.011])
    durations = iter([9.0, 0.25])

    assert (
        quietly(
            lambda: next(durations),
            host_may_be_late=_BUDGET,
            threads=2,
            probe=probe,
        )
        == 0.25
    )


def test_a_duration_the_process_waited_on_the_disk_for_is_retaken(scripted: _Script) -> None:
    """Flips if :func:`quietly` keeps a duration over which the process took major page faults (one side of a ratio
    stretched by the host's memory, not the code), or does not keep the clean retake."""
    scripted([0.0, 0.0], faults=[12, 0])
    durations = iter([9.0, 0.25])

    assert quietly(lambda: next(durations), host_may_be_late=_BUDGET) == 0.25


@pytest.mark.loop_timing
async def test_a_planted_block_on_a_quiet_host_is_trusted_and_red() -> None:
    """30 ms held on the loop: the host's own loop, in its own process, is not late for it, so the measurement is
    trusted and the judgement is red."""

    async def measure() -> tuple[list[Tick], list[Tick]]:
        with HostTicker() as host:
            held = await ticks_while(_held_for(0.03))
        return held, host.ticks

    held, host = await trusted(measure, _window, host_may_be_late=_BUDGET)
    assert added_lateness(held, host) >= _BUDGET


@pytest.fixture
def spin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[list[float]], tuple[Callable[[int], float], list[int]]]:
    """a scripted CPU probe for :func:`trusted`'s ``probe=``: each call makes a new one (a new session's), answering
    the given seconds take by take, with the host record under ``tmp_path``; returns it and the thread counts it was
    asked for."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    def script(seconds: list[float]) -> tuple[Callable[[int], float], list[int]]:
        taken = iter(seconds)
        asked: list[int] = []

        def probe(threads: int) -> float:
            asked.append(threads)
            return next(taken)

        return probe, asked

    return script


def _performance_cores() -> int:
    """the host's performance cores as its OS reports them: Apple silicon's perflevel0, every usable core elsewhere."""
    usable = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    if sys.platform == "darwin":
        answered = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.perflevel0.logicalcpu"], capture_output=True, text=True, check=False
        ).stdout.strip()
        if answered.isdigit():
            return max(1, min(int(answered), usable))
    return usable


def _on_time(windows: list[tuple[list[Tick], list[Tick]]]) -> Callable[[], Awaitable[tuple[list[Tick], list[Tick]]]]:
    """a measurement handing back ``windows`` in turn."""
    handed = iter(windows)

    async def measure() -> tuple[list[Tick], list[Tick]]:
        return next(handed)

    return measure


#: two loop windows the host's idle loop was on time over
_WINDOWS = [([(0.05, 0.15)], _quiet_host(0.0, 0.2)), ([(0.25, 0.35)], _quiet_host(0.2, 0.4))]


async def test_a_window_on_crowded_cores_is_retaken_though_the_idle_loop_was_on_time(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a multi-thread measurement whose threads waited for cores is kept because a 1 ms idle loop stayed
    punctual (a real-size serving read went 2.0x on a 10-core host at load ~9), or a retake on free cores is not."""
    scripted([0.0])
    probe, asked = spin([0.010, 0.010, 0.024, 0.010, 0.011])

    ticks, _ = await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=2,
        probe=probe,
    )
    assert ticks == [(0.25, 0.35)]
    assert asked == [min(2, _performance_cores())] * 5, "the session's first take, then before and after each attempt"


async def test_crowded_cores_in_every_attempt_could_not_measure(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a multi-thread measurement taken on crowded cores every time passes, is judged, or retakes without
    bound."""
    scripted([0.0])
    probe, _ = spin([0.010, *([0.020] * 6)])
    taken: list[int] = []

    async def measure() -> tuple[list[Tick], list[Tick]]:
        taken.append(1)
        return _WINDOWS[0]

    with pytest.raises(CouldNotMeasure, match=r"^could not measure: the path's threads waited for cores"):
        await trusted(
            measure,
            _window,
            host_may_be_late=_BUDGET,
            threads=4,
            attempts=3,
            probe=probe,
        )
    assert len(taken) == 3


async def test_a_measurement_naming_no_threads_spins_nothing_and_one_thread_spins_one(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a measurement that names no threads pays for the spin, or a one-thread CPU measurement (a thread's
    own CPU time, which a busy sibling core or a throttled one inflates) is not checked on one thread."""
    scripted([0.0])
    probe, asked = spin([0.010] * 3)

    await trusted(_on_time(_WINDOWS), _window, host_may_be_late=_BUDGET, probe=probe)
    assert asked == []
    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=probe,
    )
    assert asked == [1, 1, 1]


async def test_the_cores_are_probed_on_a_thread_while_the_test_s_loop_waits(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if :func:`trusted` takes the spin on the loop's own thread: the spin's start, join and record held a test's
    loop past the loop-stall guard's 0.25 s on the pool's slowest timing host (brooks-nas, 2026-12-17)."""
    scripted([0.0])
    probe, asked = spin([0.010] * 3)
    loop_thread = threading.get_ident()
    probed_on: list[int] = []

    def where(threads: int) -> float:
        probed_on.append(threading.get_ident())
        return probe(threads)

    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=where,
    )
    assert asked == [1, 1, 1]
    assert loop_thread not in probed_on, "the spin was taken on the test's loop"


async def test_the_reference_is_the_host_s_fastest_spin_and_a_faster_take_lowers_it(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if crowding is judged against anything but the lower of the session's first take and the host's record,
    or a faster take does not lower the record: first take 10 ms; 12 ms reads 1.20x; 8 ms is the fastest yet, so the
    next 12 ms reads 1.50x."""
    scripted([0.0])
    probe, _ = spin([0.010, 0.012, 0.008, 0.012, 0.008])

    with pytest.raises(CouldNotMeasure, match=r"took 1\.20x .*took 1\.50x"):
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=4,
            attempts=2,
            cpu_may_be_crowded=0.0,
            probe=probe,
        )


async def test_a_session_busy_from_its_start_judges_against_the_host_s_record(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a session busy from start to finish calibrates itself busy: its first take (slow) loses to the
    host's record, so its slow windows read crowded."""
    scripted([0.0])
    quiet, _ = spin([0.010] * 3)
    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=4,
        probe=quiet,
    )
    scripted([0.0])
    busy, _ = spin([0.030] * 3)

    with pytest.raises(CouldNotMeasure, match=r"took 3\.00x"):
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=4,
            attempts=1,
            probe=busy,
        )


async def test_a_host_with_no_record_and_a_busy_start_trusts_nothing(
    tmp_path: Path,
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a host with no record calibrates on a first take its idle loop was late over, or such a session
    trusts any multi-thread window."""
    scripted([0.05])
    probe, _ = spin([0.030])
    taken: list[int] = []

    async def measure() -> tuple[list[Tick], list[Tick]]:
        taken.append(1)
        return _WINDOWS[0]

    with pytest.raises(CouldNotMeasure, match=r"^could not measure: no quiet reference"):
        await trusted(
            measure,
            _window,
            host_may_be_late=_BUDGET,
            threads=4,
            attempts=1,
            probe=probe,
        )
    assert taken == [1]
    assert not list(tmp_path.rglob("*.json")), "a busy session's take must never become the host's record"


async def test_a_spin_runs_on_the_performance_cores_at_most(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a path's threads past the host's performance cores spin on its efficiency cores too (an idle Apple
    host of 4 + 6 cores read 2x across all ten)."""
    cores = _performance_cores()
    for path in (1, 2, cores, cores + 1, 64):
        scripted([0.0])
        probe, asked = spin([0.010] * 3)
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=path,
            probe=probe,
        )
        assert asked == [min(path, cores)] * 3, f"a path on {path} threads"


class _Cores:
    """scripted cores for the module's own probe's ``spun=`` (:data:`_OWN_PROBE`), idle until the probe that made
    them: a block takes 1 ms on warm cores and 2 ms on cold ones. ``cold`` cores are slow for their first 100 blocks (clocked down, or the
    threads first placed on slow cores: an Apple M4 reached its top clock ~105 ms into a spin); ``crowded`` ones are
    slow on every block (their threads wait for a core throughout)."""

    def __init__(self, *, cold: bool, crowded: bool) -> None:
        self._cold_blocks = 100 if cold else 0
        self._crowded = crowded

    def __call__(self, threads: int, rounds: int) -> float:
        seconds = 0.0
        for _ in range(rounds):
            seconds += 0.002 if self._crowded or self._cold_blocks > 0 else 0.001
            self._cold_blocks = max(0, self._cold_blocks - 1)
        return seconds


#: the module's own probe, as :func:`trusted` declares it (its ``probe=`` default, the host's spin unless a test
#: scripts one); it takes the cores it spins on as ``spun=``. Read off the front door's signature so the warm-up and
#: takes the test judges are the module's own
_OWN_PROBE: Final = cast(Callable[..., float], inspect.signature(trusted).parameters["probe"].default)


def _cores_probe(*, cold: bool, crowded: bool) -> Callable[[int], float]:
    """a ``probe=`` taking the module's own probe on fresh scripted cores (:class:`_Cores`) each time: the cores idle
    between probes, as they do over a window that waits."""
    return lambda threads: _OWN_PROBE(threads, spun=_Cores(cold=cold, crowded=crowded))


async def test_cores_slow_only_as_a_probe_starts_are_not_crowded_and_cores_slow_throughout_are(
    scripted: Callable[[list[float]], None], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Flips if a probe on cores slow only for its start (an idle machine's: clocked down a moment before) reads them
    crowded against the host's record, set on warm cores -- 41 of 50 such probes read past 1.50x on an idle Apple M4,
    and four speed tests ended "could not measure" on a quiet host -- or if cores slow on every spin stop reading
    crowded."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    scripted([0.0, 0.0, 0.0])
    # the host's record: a probe on warm cores (one right after a window's work)
    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=_cores_probe(cold=False, crowded=False),
    )

    ticks, _ = await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        attempts=1,
        probe=_cores_probe(cold=True, crowded=False),
    )

    assert ticks == _WINDOWS[0][0]
    with pytest.raises(CouldNotMeasure, match=r"waited for cores before the window and after it: .* took 2\.00x"):
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=1,
            attempts=1,
            probe=_cores_probe(cold=False, crowded=True),
        )


async def test_crowding_says_which_side_of_the_window_was_slow_with_both_numbers(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if a crowded window's failure says only the worse side: slow before the window points at the host (or
    the test's earlier work), slow only after it at the window's own leftover work, and the message must tell them
    apart, with both numbers."""
    scripted([0.0, 0.0])
    slow_before, _ = spin([0.010, 0.020, 0.010])
    with pytest.raises(
        CouldNotMeasure,
        match=(
            r"the path's threads waited for cores before the window: a spin on them took 2\.00x the host's fastest "
            r"before the window and 1\.00x after it \(past 1\.50x\)"
        ),
    ):
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=1,
            attempts=1,
            probe=slow_before,
        )

    slow_after, _ = spin([0.010, 0.010, 0.020])
    with pytest.raises(
        CouldNotMeasure,
        match=r"waited for cores after it: a spin on them took 1\.00x the host's fastest before the window and 2\.00x",
    ):
        await trusted(
            _on_time(_WINDOWS),
            _window,
            host_may_be_late=_BUDGET,
            threads=1,
            attempts=1,
            probe=slow_after,
        )


async def test_a_record_of_another_spin_shape_is_never_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
) -> None:
    """Flips if the host's record of the old probe (no warm-up, 3 spins: its fastest set on warm cores) is compared
    with a probe of the new shape: a record 10x faster under the old key leaves a quiet window trusted, and stays as
    it was beside the new shape's own."""
    # the key the new shape records under, learned from a run on a record of its own: ``<host>|<model>|1|<shape>``
    learned = tmp_path / "learned"
    monkeypatch.setenv("XDG_CACHE_HOME", str(learned))
    scripted([0.0, 0.0])
    learning, _ = spin([0.010] * 3)
    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=learning,
    )
    (new_key,) = json.loads((learned / "threetears" / "cpu-spin-reference.json").read_text(encoding="utf-8"))
    host, model, threads, shape = new_key.split("|")
    assert (host, threads) == (socket.gethostname(), "1") and shape, new_key
    old_key = f"{host}|{model}|{threads}"  # the old key's own spelling: no shape
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    records = tmp_path / "threetears" / "cpu-spin-reference.json"
    records.parent.mkdir(parents=True)
    records.write_text(json.dumps({old_key: 0.001}), encoding="utf-8")
    probe, _ = spin([0.010] * 3)

    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=probe,
    )

    held = json.loads(records.read_text(encoding="utf-8"))
    assert held[old_key] == 0.001
    assert held[f"{old_key}|{shape}"] == 0.010  # the key names the shape


def _hogged(threads: int) -> Callable[[], None]:
    """start ``threads`` threads hashing off the interpreter lock; returns what stops them."""
    stop = threading.Event()

    def hog() -> None:
        while not stop.is_set():
            hashlib.sha256(bytes(1 << 20)).digest()

    hogs = [threading.Thread(target=hog) for _ in range(threads)]
    for thread in hogs:
        thread.start()

    def stopped() -> None:
        stop.set()
        for thread in hogs:
            thread.join()

    return stopped


async def _nothing() -> tuple[list[Tick], list[Tick]]:
    """a measurement of nothing: no loop ticks, so the host's idle loop is judged over no window."""
    return [], []


@pytest.mark.loop_timing
async def test_a_spin_planted_on_the_path_s_threads_makes_the_window_untrusted_and_a_quiet_one_is_trusted() -> None:
    """Red first: a spin on the path's threads beside the measurement makes it untrusted ("could not measure"); the
    same measurement on a quiet host is trusted -- on a host of fast and slow cores too, asked for more threads than
    it has fast cores (the efficiency cores alone must not trip it). The planted spin takes every core the path's
    threads can run on, not only the fast ones its probe spins on: hogs on the fast cores alone leave a host of fast
    and slow cores' slow ones free, and the probe's threads only move there (about 1.5x on an Apple 4 + 6, the limit
    itself), which says nothing about a planted crowd."""
    path = 64

    assert await trusted(_nothing, _window, host_may_be_late=0.020, threads=path) == ([], [])
    stop = _hogged(min(path, getattr(os, "process_cpu_count", os.cpu_count)() or 1))
    try:
        with pytest.raises(CouldNotMeasure, match="waited for cores"):
            await trusted(_nothing, _window, host_may_be_late=1.0, threads=path)
    finally:
        stop()


# -- the host's sysctl values, read through the C library ------------------------------------------------------------
#
# The module reads macOS sysctl values through the C library's sysctlbyname (never by running ``sysctl``) for two
# things a caller sees: the performance cores a spin runs on (``hw.perflevel0.logicalcpu``, the threads ``probe`` is
# asked for) and the CPU model in the host's record key (``machdep.cpu.brand_string``, the record file's
# ``<host>|<model>|<threads>``). A broken read answers "" and falls back silently (every usable core; the platform's
# own names), so these tests read both through ``trusted`` and compare them with the ``sysctl`` program's answers.


def _recorded(tmp_path: Path) -> tuple[str, int]:
    """the CPU model and spin threads of the one host record key ``trusted`` wrote under ``tmp_path``."""
    records = list(tmp_path.rglob("*.json"))
    assert len(records) == 1, f"one host record expected under {tmp_path}: {records}"
    keys = list(json.loads(records[0].read_text(encoding="utf-8")))
    assert len(keys) == 1, f"one record key expected: {keys}"
    _, model, threads, shape = keys[0].split("|")
    # the spin's shape as the module spells it: ``sha256-1MiB-warm<rounds>-<takes>x<rounds>``
    assert re.fullmatch(r"sha256-1MiB-warm\d+-\d+x\d+", shape), f"the record key names the spin's shape: {keys[0]}"
    return model, int(threads)


def _sysctl_program(name: str) -> str:
    """the value the ``sysctl`` program answers for ``name`` (the independent source), "" for none."""
    return subprocess.run(
        ["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, check=False, timeout=30
    ).stdout.strip()


@pytest.mark.skipif(sys.platform != "darwin", reason="sysctlbyname is macOS's: elsewhere the module reads no sysctl")
async def test_the_performance_cores_read_through_the_c_library_are_the_sysctl_program_s(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
    tmp_path: Path,
) -> None:
    """Flips if the integer read breaks: a spin is asked for, and recorded under, ``hw.perflevel0.logicalcpu``
    threads as the ``sysctl`` program reads it, never every usable core (what a broken read falls back to)."""
    usable = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    answered = _sysctl_program("hw.perflevel0.logicalcpu")
    if not answered.isdigit() or int(answered) >= usable:
        pytest.skip(f"perflevel0 is {answered!r} of {usable} usable cores: a broken read would answer the same")
    scripted([0.0])
    probe, asked = spin([0.010] * 3)

    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=64,
        probe=probe,
    )

    assert asked == [int(answered)] * 3
    assert _recorded(tmp_path)[1] == int(answered)


@pytest.mark.skipif(sys.platform != "darwin", reason="sysctlbyname is macOS's: elsewhere the model is /proc/cpuinfo's")
async def test_the_cpu_model_read_through_the_c_library_is_the_sysctl_program_s(
    scripted: Callable[[list[float]], None],
    spin: Callable[[list[float]], tuple[Callable[[int], float], list[int]]],
    tmp_path: Path,
) -> None:
    """Flips if the string read breaks: the host record's key names ``machdep.cpu.brand_string`` as the ``sysctl``
    program reads it -- whole, no NUL, never the platform's own names a broken read falls back to."""
    brand = _sysctl_program("machdep.cpu.brand_string")
    assert brand, "the sysctl program names no CPU model on this macOS host"
    scripted([0.0])
    probe, _ = spin([0.010] * 3)

    await trusted(
        _on_time(_WINDOWS),
        _window,
        host_may_be_late=_BUDGET,
        threads=1,
        probe=probe,
    )

    model = _recorded(tmp_path)[0]
    assert "\0" not in model
    assert model == brand


#: a fresh process (the reads are cached a process, so an earlier test's read would answer instead) that runs
#: ``trusted`` twice on 64 threads with a scripted probe and a quiet host loop, the C library as ``argv[1]`` says:
#: ``missing`` one with no sysctlbyname (Linux's own; on macOS a stand-in), ``unknown`` macOS's asked every name as one
#: the host has none of, ``real`` as it is. The module's macOS branch is taken on any host. Prints, a run each, the
#: threads the probe was asked for and the C library loads so far.
_SYSCTL_CHILD = r"""
import asyncio, ctypes, ctypes.util, json, sys, time

from threetears.core.testing import loop_lateness
from threetears.core.testing.loop_lateness import trusted

mode, host = sys.argv[1], sys.platform
libc = ctypes.util.find_library("c")
real = ctypes.CDLL
loads = []


class NoSysctl:
    "a C library with no sysctlbyname"


class UnknownNames:
    "the C library, asked every name as one the host has none of"

    def __init__(self, held):
        self.held = held

    def sysctlbyname(self, name, *rest):
        return self.held.sysctlbyname(b"threetears.no.such.name", *rest)


def cdll(name, *args, **kwargs):
    held = real(name, *args, **kwargs)
    if name != libc:
        return held
    loads.append(name)
    if mode == "missing" and host == "darwin":
        return NoSysctl()
    if mode == "unknown":
        return UnknownNames(held)
    return held


class QuietHost:
    "a host idle loop on time over every block it ticks beside"

    def __enter__(self):
        self.began = time.perf_counter()
        return self

    def __exit__(self, *exc):
        ended = time.perf_counter()
        self.ticks = [(self.began, ended + 0.001), (ended + 0.001, ended + 0.002)]


async def nothing():
    return [], []


ctypes.CDLL = cdll
loop_lateness.HostTicker = QuietHost
sys.platform = "darwin"
runs = []
for _ in range(2):
    asked = []

    def probe(threads, asked=asked):
        asked.append(threads)
        return 0.010

    asyncio.run(
        trusted(nothing, lambda m: m, host_may_be_late=0.020, threads=64, probe=probe, disk_waits=lambda: 0)
    )
    runs.append({"asked": asked, "loads": len(loads)})
print(json.dumps(runs))
"""


def _sysctl_child(mode: str, tmp_path: Path) -> list[dict[str, Any]]:
    """run :data:`_SYSCTL_CHILD` in ``mode``; its two runs."""
    env = {**os.environ, "XDG_CACHE_HOME": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-c", _SYSCTL_CHILD, mode], capture_output=True, text=True, env=env, check=False, timeout=120
    )
    assert done.returncode == 0, f"the {mode} read raised:\n{done.stderr}"
    runs: list[dict[str, Any]] = json.loads(done.stdout.strip().splitlines()[-1])
    return runs


def test_a_c_library_with_no_sysctlbyname_answers_nothing_and_never_raises(tmp_path: Path) -> None:
    """Flips if a C library with no sysctlbyname (Linux's, here on Linux; a stand-in on macOS) raises out of the
    read, or answers anything but nothing: the spin then runs on every usable core."""
    usable = getattr(os, "process_cpu_count", os.cpu_count)() or 1

    runs = _sysctl_child("missing", tmp_path)

    assert [run["asked"] for run in runs] == [[min(64, usable)] * 3] * 2
    assert runs[0]["loads"] >= 1, "the read never loaded the C library: nothing was tested"


@pytest.mark.skipif(sys.platform != "darwin", reason="only macOS's C library answers sysctlbyname for a name")
def test_a_name_the_host_has_none_of_answers_nothing(tmp_path: Path) -> None:
    """Flips if a name macOS has no value for (the C library answers ENOENT) is read as anything but nothing: the
    spin then runs on every usable core, never on a count read from a failed call's buffer."""
    usable = getattr(os, "process_cpu_count", os.cpu_count)() or 1

    runs = _sysctl_child("unknown", tmp_path)

    assert [run["asked"] for run in runs] == [[min(64, usable)] * 3] * 2


def test_a_sysctl_value_is_read_once_a_process(tmp_path: Path) -> None:
    """Flips if the read is not cached: a second ``trusted`` in the same process loads the C library no more times
    than the first did (a host's cores and model do not change under a process)."""
    runs = _sysctl_child("real", tmp_path)

    assert runs[0]["loads"] >= 1, "the read never loaded the C library: nothing was tested"
    assert runs[1]["loads"] == runs[0]["loads"]
