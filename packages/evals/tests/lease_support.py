"""Two processes over one store, a store clock a test sets, a holder's clock a test drives, and a launched run held
mid-flight: lease test support.

Shared by ``test_job_leases.py``, ``test_run_resume.py`` and ``test_sweep_resume.py``. Two "processes" are two launching hosts over one store,
each with its own job manager and its own leases, so its own holder id — which is what two processes sharing a
database are to the engine.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import heapq
import itertools
import uuid
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.evals.kernel import JobLeases
from threetears.evals.ops import LaunchArguments, OpsHost, SweepArguments, SweepArm, job_poll, run_job_id, run_launch
from threetears.evals.ops.jobs import parse_job_id
from threetears.evals.schema import IdSource
from threetears.evals.schema.models import ArmSchedule
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.fixtures.toyhost.kind import ScriptedExtractionClient
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.ops_support import TOYHOST_SCOPE, TOYHOST_SUBJECT

__all__ = [
    "T0",
    "ClockedStore",
    "DrivenClock",
    "HandClock",
    "HeldGate",
    "driven_leases",
    "held_extraction",
    "launched_arm",
    "launched_run",
    "other_process",
    "renewed_at",
    "style_sweep",
    "supplied_ids",
    "until",
]

#: When the clocked store's clock starts.
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)


class HandClock:
    """The clock a test hands the engine (``EvalStorage(clock=)``), set by hand: this process's clock, not a store's."""

    def __init__(self, at: datetime = T0) -> None:
        """Start the clock at ``at``."""
        self.at = at

    def __call__(self) -> datetime:
        """The time, as the test set it."""
        return self.at


def supplied_ids() -> tuple[IdSource, list[uuid.UUID]]:
    """An id source a test hands the engine, and every id it has handed out, in order: time-ordered uuid7s it chose."""
    handed: list[uuid.UUID] = []
    counted = itertools.count(1)

    def ids() -> uuid.UUID:
        handed.append(uuid.UUID(f"01900000-0000-7000-8000-{next(counted):012x}"))
        return handed[-1]

    return ids, handed


class ClockedStore(InMemoryDocumentStore):
    """An in-memory store keeping a clock of its own, which the test sets — a database server's clock, in effect."""

    def __init__(self, at: datetime = T0) -> None:
        """Start the clock at ``at``."""
        super().__init__()
        self.at = at

    def now(self) -> datetime:
        """The store's time, as the test set it."""
        return self.at


class DrivenClock:
    """A lease holder's own clock and sleep, moved only by the test, and a clocked store's time moved with it.

    Handed to :class:`~threetears.evals.kernel.JobLeases` as ``clock=driven, sleep=driven.sleep``. Time stands still
    until :meth:`advance_to` moves it, and a wait the holder makes — its renewal interval, a backoff, the bound on a
    store call — ends only when time is moved to or past its end. So a lease lapses at the instant the test says and
    no other: a loaded runner stalling the process (which lapsed 1-3 s real-time leases in CI) moves nothing, and an
    assertion at a boundary (just before the expiry, at it) is exact. Real time is left only in :func:`until`'s
    generous bound on how long the test waits for what the holder does next.

    A store handed in reads ``T0 + now`` as its time (:class:`ClockedStore`), so the expiry every reader honours and
    the holder's own count move together, as on one machine; a test that skews them sets the store's time itself.
    """

    def __init__(self, store: ClockedStore | None = None) -> None:
        """Start at 0 s, ``store`` (if any) at :data:`T0`."""
        self.now = 0.0
        self.store = store
        # (when it ends, order made, its future): this test's own waits, a heap, moved on the test's loop only.
        self._waits: list[tuple[float, int, asyncio.Future[None]]] = []
        self._made = 0
        self._move_store()

    def __call__(self) -> float:
        """The holder's monotonic time, in seconds; safe from any thread (one float read)."""
        return self.now

    async def sleep(self, seconds: float) -> None:
        """Wait until the test moves time ``seconds`` past now; a wait of none yields to the loop once."""
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        woken: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._made += 1
        heapq.heappush(self._waits, (self.now + seconds, self._made, woken))
        await woken

    def waiting(self) -> list[float]:
        """When each wait still pending ends, earliest first."""
        return sorted(end for end, _, woken in self._waits if not woken.done())

    async def waits(self, count: int = 1) -> None:
        """Wait until at least ``count`` waits are pending: the holder has reached them, so time can move."""
        await until(lambda: len(self.waiting()) >= count)

    def advance_to(self, at: float) -> None:
        """Move time to ``at`` and end every wait ending at or before it, in the order they end."""
        assert at >= self.now, f"time moves forward only: {at} < {self.now}"
        self.now = at
        self._move_store()
        while self._waits and self._waits[0][0] <= at:
            _, _, woken = heapq.heappop(self._waits)
            if not woken.done():
                woken.set_result(None)

    async def run_out[T](self, awaitable: Awaitable[T]) -> T:
        """Await ``awaitable``, moving time to each pending wait's end in turn until it is done: a shutdown at a
        test's end, whose bounds would otherwise wait on a clock nothing moves."""
        done = asyncio.ensure_future(awaitable)
        async with asyncio.timeout(10):
            while not done.done():
                await asyncio.sleep(0.01)
                if not done.done() and (pending := self.waiting()):
                    self.advance_to(pending[0])
        return await done

    def _move_store(self) -> None:
        if self.store is not None:
            self.store.at = T0 + timedelta(seconds=self.now)


def driven_leases(monkeypatch: pytest.MonkeyPatch, store: ClockedStore | None = None) -> DrivenClock:
    """The clock every host built from here on keeps its job leases by, moved only by the test.

    A launching host builds its own leases, on this process's clock; here they are built on the test's, so a job started
    through the host lapses at the instant the test says and no other, however long the machine stalls. Every host built
    under it (:func:`other_process` builds one) shares the one clock, as processes on one machine do.

    :param monkeypatch: Undoes it at the test's end.
    :param store: The store whose time moves with the clock; ``None`` for a test that sets the two apart.
    :return: The clock.
    """
    clock = DrivenClock(store)
    built = functools.partial(JobLeases, clock=clock, sleep=clock.sleep)
    monkeypatch.setattr("threetears.evals.run.launch.JobLeases", built)
    return clock


async def renewed_at(clock: DrivenClock, at: float) -> None:
    """Move time to ``at``, the end of a renewal interval, and wait until every renewal due then is done with.

    Done with, not merely landed: the holder starts no renewal of a record whose last one is still running, so time moved
    on at the store's word alone would leave that record unrenewed until the interval after. An expiry the renewals start
    is one of them, and is waited for too.
    """
    await clock.waits()
    clock.advance_to(at)
    await until(lambda: bool(clock.waiting()) and not _renewing())


def _renewing() -> bool:
    """Whether any renewal, or expiry, of a held lease is still running."""
    return any(task.get_name().startswith("eval-job-lease-") for task in asyncio.all_tasks())


def other_process(host: OpsHost) -> OpsHost:
    """Another process over the same store: its own job manager and leases, so its own holder id."""
    return dataclasses.replace(host, launch=dataclasses.replace(host.launch))


async def until(condition: Any, *, timeout: float = 10.0) -> None:
    """Wait until ``condition()`` holds, failing after ``timeout`` seconds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


class HeldGate(asyncio.Event):
    """The gate held extractions wait on, counting them: how many it held, and how many of those have since ended."""

    def __init__(self) -> None:
        """Nothing held yet."""
        super().__init__()
        self.held = 0
        self.released = 0


def held_extraction(monkeypatch: pytest.MonkeyPatch, *, passing: int = 0) -> HeldGate:
    """Hold every extraction after the first ``passing`` until the returned event is set, so a run stays running.

    :param monkeypatch: Patches the toy extractor's client.
    :ptype monkeypatch: pytest.MonkeyPatch
    :param passing: How many extractions go through at once before the rest wait.
    :ptype passing: int
    :return: The gate; setting it lets every held extraction, and every later one, through.
    :rtype: HeldGate
    """
    gate = HeldGate()
    extract = ScriptedExtractionClient.extract
    let_through = [passing]

    async def held(self: ScriptedExtractionClient, request: Any) -> Any:
        if let_through[0] > 0:
            let_through[0] -= 1
            return await extract(self, request)
        gate.held += 1
        try:
            await gate.wait()
            return await extract(self, request)
        finally:
            gate.released += 1

    monkeypatch.setattr(ScriptedExtractionClient, "extract", held)
    return gate


async def launched_run(host: OpsHost, k_runs: int = 1, *, max_cost_usd: float | None = None) -> str:
    """Launch one arm of ``k_runs`` repeats on ``host`` and wait until its run has started; the run's id.

    Started is read as no longer ``pending``: a run its cap stops at its first cell can be ``budget_stopped`` before
    any poll catches it ``running``.
    """
    _launch_id, run_id = await launched_arm(host, k_runs, max_cost_usd=max_cost_usd)
    return run_id


async def launched_arm(host: OpsHost, k_runs: int = 1, *, max_cost_usd: float | None = None) -> tuple[str, str]:
    """:func:`launched_run`, answering the launch's record id beside the run's.

    A test that lets the holder go on after its run is lost waits for the launch's task to end as well: until it
    ends, the launch's record is stored running, and a read once its lease has lapsed writes it lost too.
    """
    arguments = LaunchArguments(
        template_id=toyhost_template().id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        models=[RUN_MODELS[0]],
        k_runs=k_runs,
        max_cost_usd=max_cost_usd,
    )
    (job,) = (await run_launch(host, arguments, TOYHOST_SCOPE)).jobs
    async with asyncio.timeout(10):
        while not (run_ids := (await job_poll(host, job.job_id, TOYHOST_SCOPE)).run_ids):
            await asyncio.sleep(0.01)
        while (await job_poll(host, run_job_id(run_ids[0]), TOYHOST_SCOPE)).status == "pending":
            await asyncio.sleep(0.01)
    _kind, launch_id, _attempt = parse_job_id(job.job_id)
    return launch_id, run_ids[0]


def style_sweep(styles: tuple[str, ...], *, arm_schedule: ArmSchedule | None, k_runs: int = 1) -> SweepArguments:
    """A sweep of one arm per prompt style, each on the first toy model and labelled by its style."""
    return SweepArguments(
        template_id=toyhost_template().id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        campaign_name="prompt styles",
        campaign_behavior="extraction accuracy",
        k_runs=k_runs,
        arms=[SweepArm(model=RUN_MODELS[0], label=style, overlays={"prompt_style": style}) for style in styles],
        arm_schedule=arm_schedule,
    )
