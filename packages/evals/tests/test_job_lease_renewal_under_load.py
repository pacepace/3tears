"""A healthy process under load keeps its job leases: renewal never waits on job work, and never gives up on contention.

The production defect (a launch of 8 runs at width 4, so about 32 cells in flight): every lease lapsed at its first
expiry and the runs were written lost while the process was alive. Renewals ran one after another on the host's
blocking executor, behind the cells' store work, and a renewal that lost three conditional writes to the holder's own
progress writes waited a whole interval. Pinned, each against the shape that failed:

- **Starved host pool**: leases renew though every worker of the loop's default executor is busy for longer than a lease.
- **One slow record** delays no other record's renewal.
- **A hung renewal** never returns, and its record still lapses at its own deadline, the others untouched.
- **Contended renewal**: tried again within the interval, after a short wait, not a whole interval later.
- **A renewal that lands late** says how late, against what interval, and whether it waited to be scheduled or on
  the store.

**Time is the test's** (:class:`~packages.evals.tests.lease_support.DrivenClock`): the holder's clock, its waits and
the store's time move only when a test moves them, so each lease lapses at the instant the test names, and a slow store
call is one the test holds while it moves time. These tests ran on wall time with 0.9-1.8 s leases and failed on a
loaded runner whenever the process stalled for longer than the margin a test left; now a stall moves nothing.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from collections.abc import Callable, Sequence
from typing import Any

import pytest


from threetears.evals.kernel import RUN_JOB, EvalStorage, JobLeases
from threetears.evals.schema import EvalRun
from threetears.evals.schema.store_port import StoreConflict
from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.lease_support import T0, ClockedStore, DrivenClock, until
from packages.evals.tests.off_loop import off_loop

SCOPE = "scope-leases"

#: The lease these tests hold, renewed every third of it (0.5 s). Its length no longer protects anything — time is
#: the test's — so it is one whose thirds and their multiples are exact in binary, and a boundary is an exact instant.
LEASE_S = 1.5

#: One renewal interval of :data:`LEASE_S`.
EVERY_S = LEASE_S / 3

#: How long a store call a test holds waits, in real time, before it gives up: only a guard against a test that
#: forgot to let it go, never reached by a passing one.
HELD_CALL_GUARD_S = 30.0


def _leases(storage: EvalStorage, clock: DrivenClock, lease_s: float = LEASE_S) -> JobLeases:
    """Leases over ``storage`` on the test's clock."""
    return JobLeases(storage, lease_s=lease_s, clock=clock, sleep=clock.sleep)


def _hold(leases: JobLeases, storage: EvalStorage, run_id: str, stop: Callable[[], object] = lambda: None) -> None:
    """Store a running run carrying a fresh lease and start renewing it (as a job manager starts a job)."""
    run = make_eval_run(id=run_id, scope_id=SCOPE, status="running", lease=off_loop(leases.grant))
    off_loop(storage.save_job_record, run.to_dict(), if_match=None, create_only=True)
    leases.hold(RUN_JOB, run_id, SCOPE, cancel=lambda _reason: None, stop=stop)


def _stored(storage: EvalStorage, run_id: str) -> EvalRun:
    record, _ = off_loop(storage.load_job_record, EvalRun, run_id, SCOPE)
    assert record is not None
    return record


def _expires(storage: EvalStorage, run_id: str) -> datetime:
    """When the stored run's lease expires."""
    lease = _stored(storage, run_id).lease
    assert lease is not None
    return lease.expires()


def _renewed_at(storage: EvalStorage, run_ids: Sequence[str], at: float, lease_s: float = LEASE_S) -> bool:
    """Whether each run's stored lease was last extended at ``at`` s: to exactly a lease past it."""
    return all(_expires(storage, run_id) == T0 + timedelta(seconds=at + lease_s) for run_id in run_ids)


def _renewal_done(storage: EvalStorage, run_ids: Sequence[str], at: float, lease_s: float = LEASE_S) -> bool:
    """Whether each run's renewal at ``at`` s has landed (:func:`_renewed_at`) and the holder is done with it: no
    renewal task of any of them still running.

    The store holds the write before the holder hears its call returned. The renewer starts no renewal of a record
    whose last one is still running, so a test that moved time on at the store's word alone (a loaded runner holding
    the renewal's thread between the two) left that record unrenewed until the next interval: a wait for a renewal
    at the time it moved to, never made.
    """
    return _renewed_at(storage, run_ids, at, lease_s) and not _renewing(run_ids)


def _renewing(run_ids: Sequence[str]) -> bool:
    """Whether a renewal task of any of ``run_ids`` is still running (the holder names each for its record)."""
    names = {f"eval-job-lease-{run_id}" for run_id in run_ids}
    return any(task.get_name() in names for task in asyncio.all_tasks())


async def _backed_off(clock: DrivenClock, next_interval: float) -> None:
    """Wait until a renewal that lost its races waits its backoff: that wait and the renewer's next interval are the
    only two pending. A refusal counted by the store comes before the holder hears of it, and till then the bound on
    the store call is pending beside the interval: two waits, the backoff not yet among them."""
    await until(lambda: len(waiting := clock.waiting()) == 2 and waiting[0] < next_interval == waiting[1])


def _live(storage: EvalStorage, store: ClockedStore, run_id: str) -> bool:
    """Whether the stored run is unended, unlost and its lease unexpired by the store's time."""
    run = _stored(storage, run_id)
    assert run.lease is not None
    return run.lost is None and run.status == "running" and run.lease.expires() > store.at


def _held(leases: JobLeases, storage: EvalStorage, run_ids: Sequence[str]) -> list[str]:
    """Hold each run as :func:`_hold` does; the list each job's ``stop`` appends its run to, as it is called."""
    stopped: list[str] = []
    for run_id in run_ids:
        _hold(leases, storage, run_id, stop=functools.partial(stopped.append, run_id))
    return stopped


def _expiry_faults(storage: EvalStorage, run_id: str) -> list[str]:
    """The faults the holder wrote on the run when it stopped the job for a whole unrenewed lease."""
    return [fault for fault in _stored(storage, run_id).faults if "could not renew it" in fault]


def _expired(leases: JobLeases, storage: EvalStorage, stopped: list[str], run_id: str) -> bool:
    """Whether the holder has begun to expire the run, or has: an expiry lets go of the record first (so it reads
    fenced), writes on it why, and stops its job."""
    return leases.fenced(run_id) or run_id in stopped or bool(_expiry_faults(storage, run_id))


async def test_leases_renew_though_every_worker_of_the_hosts_pool_is_busy_for_longer_than_a_lease() -> None:
    store = ClockedStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    host_pool = ThreadPoolExecutor(max_workers=2)
    asyncio.get_running_loop().set_default_executor(host_pool)
    leases = _leases(storage, clock)
    cells_done = threading.Event()
    try:
        # the host's cells: every worker occupied for the whole test, until it has looked
        for _ in range(2):
            host_pool.submit(cells_done.wait, HELD_CALL_GUARD_S)
        ids = [f"run-{n}" for n in range(9)]
        stopped = _held(leases, storage, ids)
        await clock.waits()

        # each interval to two and a half leases: a lease not renewed would have lapsed twice over
        for interval in range(1, 8):
            at = interval * EVERY_S
            clock.advance_to(at)
            await until(lambda at=at: _renewal_done(storage, ids, at))

        assert all(_live(storage, store, run_id) for run_id in ids), (
            "every lease renewed while the host's pool was busy"
        )
        assert not any(_expired(leases, storage, stopped, run_id) for run_id in ids), "no holder expired its lease"
    finally:
        cells_done.set()
        await clock.run_out(leases.shut_down())
        host_pool.shutdown(wait=True)


class _SlowRecordStore(ClockedStore):
    """A store whose writes of one record do not return until the test lets them (:attr:`recovered`), as a stalled
    round-trip does; :attr:`writing` says one is under way. A test moves time while it holds one."""

    def __init__(self, slow_id: str) -> None:
        super().__init__()
        self.slow_id = slow_id
        self.writing = threading.Event()
        self.recovered = threading.Event()

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Write, once let go, when the record is the slow one and the write is not its creation."""
        if document.get("id") == self.slow_id and not create_only:
            self.writing.set()
            self.recovered.wait(HELD_CALL_GUARD_S)
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_one_slow_record_delays_no_other_records_renewal() -> None:
    store = _SlowRecordStore("run-slow")
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _leases(storage, clock)
    try:
        stopped = _held(leases, storage, ("run-slow", "run-b", "run-c"))  # the slow one is renewed first
        await clock.waits()

        # past one lease while the slow record's first renewal is held: a record waiting on it would have lapsed
        for interval in range(1, 5):
            at = interval * EVERY_S
            clock.advance_to(at)
            await until(lambda at=at: store.writing.is_set() and _renewal_done(storage, ("run-b", "run-c"), at))

        assert _renewed_at(storage, ("run-slow",), 0.0), "the slow record's renewal never landed while it was held"
        assert _live(storage, store, "run-b") and _live(storage, store, "run-c")
        assert not _expired(leases, storage, stopped, "run-b") and not _expired(leases, storage, stopped, "run-c")
    finally:
        store.recovered.set()
        await clock.run_out(leases.shut_down())


class _ContendedStore(ClockedStore):
    """A store refusing the first ``refusals`` conditional writes of a record, as the holder's own writes make it."""

    def __init__(self, clock: DrivenClock) -> None:
        super().__init__()
        self.clock = clock
        self.refusals = 0
        self.landed_at: float | None = None

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a conditional write while refusals remain; note when, on the holder's clock, the first one lands."""
        if if_match is not None:
            if self.refusals > 0:
                self.refusals -= 1
                raise StoreConflict("another writer moved the record")
            if self.landed_at is None:
                self.landed_at = self.clock()
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_renewal_that_loses_its_races_is_tried_again_within_the_interval() -> None:
    clock = DrivenClock()
    store = _ContendedStore(clock)
    clock.store = store
    storage = EvalStorage(store)
    leases = _leases(storage, clock, lease_s=3.0)  # renewed every second; a contended retry waits 1/8 to 1/4 s
    try:
        stopped = _held(leases, storage, ("run-a",))
        store.refusals = 6  # two whole renewals' attempts lost
        await clock.waits()

        clock.advance_to(1.0)  # the first renewal: loses its three attempts, and waits a backoff
        await until(lambda: store.refusals == 3)
        await _backed_off(clock, 2.0)  # the backoff, and the renewer's next interval at 2 s
        clock.advance_to(1.25)  # the longest backoff a 1 s interval allows: the retry loses its three too
        await until(lambda: store.refusals == 0)
        await _backed_off(clock, 2.0)
        clock.advance_to(1.5)  # the second retry lands

        await until(lambda: store.landed_at is not None and not _renewing(("run-a",)))
        assert store.landed_at == 1.5, "after the first interval and two short backoffs, not another interval"
        assert clock.waiting() == [2.0], "the next interval had not come: the renewal was not left to it"
        assert _renewed_at(storage, ("run-a",), 1.5, lease_s=3.0), "the lease was extended from when it landed"
        assert not _expired(leases, storage, stopped, "run-a"), "the lease the lost races delayed was not expired"
    finally:
        await clock.run_out(leases.shut_down())


class _HangingRenewalStore(ClockedStore):
    """A store whose first conditional write of one record never returns (until ``release``), as a hung hop does."""

    def __init__(self, hung_id: str) -> None:
        super().__init__()
        self.hung_id = hung_id
        self.release = threading.Event()  # never set while a test asserts; set after, so the worker thread ends
        self.hung = threading.Event()
        self._hang_next = True

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Block the first conditional write of the hung record; every other write goes through."""
        if document.get("id") == self.hung_id and if_match is not None and self._hang_next:
            self._hang_next = False
            self.hung.set()
            self.release.wait()
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_renewal_that_never_returns_expires_its_own_record_at_the_lease_and_no_other() -> None:
    store = _HangingRenewalStore("run-hung")
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _leases(storage, clock)
    stopped_at: list[float] = []

    def stop_hung() -> None:
        stopped.append("run-hung")
        stopped_at.append(clock())

    try:
        stopped = _held(leases, storage, ("run-b",))
        _hold(leases, storage, "run-hung", stop=stop_hung)
        await clock.waits()

        clock.advance_to(EVERY_S)  # the first renewal: run-hung's store call hangs, given the 1 s left of its lease
        await until(lambda: store.hung.is_set() and _renewal_done(storage, ("run-b",), EVERY_S))
        clock.advance_to(2 * EVERY_S)
        await until(lambda: _renewal_done(storage, ("run-b",), 2 * EVERY_S))

        clock.advance_to(LEASE_S - 2**-10)  # just short of a whole lease unrenewed: still held
        assert stopped == [] and not leases.fenced("run-hung"), "not a moment before its lease ran out"

        clock.advance_to(LEASE_S)  # the hung call's deadline: the lease, whole and unrenewed
        await until(lambda: bool(stopped) and bool(_expiry_faults(storage, "run-hung")))
        await until(lambda: _renewal_done(storage, ("run-b",), LEASE_S))

        assert stopped_at == [LEASE_S], "stopped at its lease exactly, not left to hang"
        assert store.hung.is_set(), "the renewal's store call is the one that hangs"
        assert stopped == ["run-hung"], "the job whose renewal hung was stopped, and only that one"
        # expired once, for its whole unrenewed lease: the expiry writes its one fault before it stops the job
        (expiry,) = _expiry_faults(storage, "run-hung")
        assert "had not returned" in expiry, f"the expiry's fault names the hung renewal: {expiry}"
        assert leases.fenced("run-hung") and not _expired(leases, storage, stopped, "run-b")
        assert _live(storage, store, "run-b"), "another record's renewals went on"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


class _RenewalRefusingHeldStore(ClockedStore):
    """A store that refuses every write moving one record's lease, and holds that record's other writes until the
    test lets each go (:attr:`go`), counting them as they begin (:attr:`held`)."""

    def __init__(self, record_id: str) -> None:
        super().__init__()
        self.record_id = record_id
        self.refused = 0
        self.held = 0
        self.go = threading.Semaphore(0)

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a write of the record that moves its lease; hold any other write of it until let go."""
        if document.get("id") == self.record_id and not create_only:
            stored = self.get(self.record_id, str(document["scope_id"]))
            if stored is not None and stored.get("lease") != document.get("lease"):
                self.refused += 1
                raise RuntimeError("the store refused the renewal")
            self.held += 1
            if not self.go.acquire(timeout=HELD_CALL_GUARD_S):
                raise RuntimeError("the test never let the held write go")
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_the_last_record_held_is_still_stopped_when_its_expirys_writes_outlast_a_renewal_interval() -> None:
    """An expiry lets go of its record before it writes why; when that was the last record held, the renewer finds
    nothing held while those writes are still landing, and must not cancel the expiry before it stops the job."""
    store = _RenewalRefusingHeldStore("run-last")
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _leases(storage, clock)
    try:
        stopped = _held(leases, storage, ("run-last",))
        await clock.waits()
        for interval in (1, 2):  # every renewal refused
            clock.advance_to(interval * EVERY_S)
            await until(lambda interval=interval: store.refused == interval)
        clock.advance_to(LEASE_S)  # a whole lease since the last extension: none left to send a renewal in; expired

        # each of the expiry's two writes (why, then the loss) outlasts two renewal intervals, and stays inside the
        # lease-long bound it is given: the renewer wakes twice with nothing held while each is under way
        for write in (1, 2):
            await until(lambda write=write: store.held == write)
            for _ in range(2):
                await clock.waits(2)  # the renewer's next interval, and the bound on the write under way
                clock.advance_to(clock.now + EVERY_S)
                assert stopped == [], "the job is stopped once the expiry's writes are done, not before"
            store.go.release()
        assert store.refused == 2, "no renewal was sent with none of the lease left"

        await until(lambda: bool(stopped) and bool(_expiry_faults(storage, "run-last")))
        assert stopped == ["run-last"], "the job whose renewals failed for a whole lease was stopped, once"
        assert leases.fenced("run-last") and not leases.holds("run-last")
        assert len(_expiry_faults(storage, "run-last")) == 1, "a fault says why it stopped, once"
    finally:
        store.go.release()
        store.go.release()
        await clock.run_out(leases.shut_down())


async def test_a_renewal_that_lands_late_says_how_late_and_why(caplog: pytest.LogCaptureFixture) -> None:
    store = _SlowRecordStore("run-slow")
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _leases(storage, clock)
    try:
        with caplog.at_level(logging.WARNING, logger="threetears.evals.kernel.job_leases"):
            for run_id in ("run-slow", "run-b"):
                _hold(leases, storage, run_id)
            await clock.waits()
            clock.advance_to(EVERY_S)  # the slow record's renewal is sent on time, and its store call is held
            await until(lambda: store.writing.is_set() and _renewal_done(storage, ("run-b",), EVERY_S))
            clock.advance_to(2 * EVERY_S)  # a whole interval later, the held call returns
            await until(lambda: _renewal_done(storage, ("run-b",), 2 * EVERY_S))
            store.recovered.set()
            await until(lambda: any("renewal landed late" in record.getMessage() for record in caplog.records))

        late = [record.getMessage() for record in caplog.records if "renewal landed late" in record.getMessage()]
        assert len(late) == 1 and "run=run-slow" in late[0], f"one line, for the late renewal only: {late}"
        # two intervals since the hold extended it; sent the moment it was due, started at once, and the store call
        # took the interval the test held it for: which wait was the slow one is exact, not read off a loaded box
        assert (
            "1.0s since the lease was last extended, against a 0.5s renewal interval and a 1.5s lease; the loop's "
            "wait 0.00s, the lease pool's wait 0.00s, the store call 0.50s"
        ) in late[0], late[0]
    finally:
        store.recovered.set()
        await clock.run_out(leases.shut_down())
