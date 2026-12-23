"""One re-grade's hold on a result's guard, over a clock the test drives: renewed past its lease, given up when it is not.

:class:`~threetears.evals.run.guarded_regrade.RegradeGuard` is driven directly here, so nothing but the guard runs and
time moves only when a test moves it (:class:`~packages.evals.tests.lease_support.DrivenClock`). What a re-judge does
with the guard it holds is ``test_claims_judge_phase.py``'s.
"""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any

import pytest

from threetears.evals.kernel import ConflictError, EvalStorage
from threetears.evals.run.guarded_regrade import RegradeGuard
from threetears.evals.schema import DEFAULT_JOB_LEASE_S, JOB_LEASE_RENEWAL_FRACTION, EvalRegradeGuard
from packages.evals.tests.lease_support import ClockedStore, DrivenClock, until
from packages.evals.tests.off_loop import off_loop

_RESULT = "result-1"
_SCOPE = "u"

#: How often a held guard is renewed.
_EVERY_S = DEFAULT_JOB_LEASE_S * JOB_LEASE_RENEWAL_FRACTION


def _guard(storage: EvalStorage, clock: DrivenClock) -> RegradeGuard:
    """A holding of the result's guard on the test's clock."""
    return RegradeGuard(storage, None, _RESULT, _SCOPE, clock=clock, sleep=clock.sleep)


def _stored(storage: EvalStorage) -> EvalRegradeGuard:
    """The guard as stored."""
    guard, _ = off_loop(storage.load_regrade_guard_with_etag, _RESULT, _SCOPE)
    assert guard is not None
    return guard


def _expiry(storage: EvalStorage) -> Any:
    """When the stored guard's lease expires."""
    holding = _stored(storage).holding
    assert holding is not None
    return holding.expires()


class _HangingStore(ClockedStore):
    """A clocked store whose next ``hanging`` reads of the guard never return until the test lets them go."""

    def __init__(self) -> None:
        """Answer every read."""
        super().__init__()
        self.hanging = 0
        self.hung = 0
        self.go = threading.Event()

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Read, hanging while told to."""
        if self.hanging:
            self.hanging -= 1
            self.hung += 1
            assert self.go.wait(10), "the test never let the hung read go"
        return super().get_with_etag(doc_id, scope_id)


async def test_a_guard_held_longer_than_one_lease_is_kept_by_its_renewals() -> None:
    """Red if the holder never renewed: at the second lease's start another re-grade would take the guard over."""
    store = ClockedStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    async with _guard(storage, clock) as held:
        for _ in range(4):  # past one whole lease, a renewal interval at a time
            before = _expiry(storage)
            await clock.waits()
            clock.advance_to(clock.now + _EVERY_S)
            await until(lambda before=before: _expiry(storage) > before)
        assert clock.now > DEFAULT_JOB_LEASE_S

        with pytest.raises(ConflictError, match=f"a re-grade of result '{_RESULT}' is running"):
            async with _guard(storage, clock):
                pytest.fail("another re-grade took a guard its holder keeps renewed")
        await held.confirm(stored="nothing was stored")
    assert _stored(storage).holding is None, "released as it ended"


async def test_a_guard_whose_renewal_hangs_is_given_up_once_its_lease_has_run_out() -> None:
    """The store stops answering while the re-grade runs: once a whole lease has passed unextended the holder writes
    nothing more, and says so, without waiting for the call that hangs."""
    store = _HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    try:
        async with asyncio.timeout(5):
            async with _guard(storage, clock) as held:
                await clock.waits()
                store.hanging = 1
                clock.advance_to(_EVERY_S)
                await until(lambda: store.hung == 1)
                await clock.waits()  # the bound on the hung renewal: what is left of the lease
                assert clock.waiting() == [pytest.approx(DEFAULT_JOB_LEASE_S)]
                clock.advance_to(DEFAULT_JOB_LEASE_S)

                with pytest.raises(
                    ConflictError,
                    match=r"is no longer this re-grade's: .* could not be renewed for 60s, its whole lease; "
                    "the trace was stored",
                ):
                    await held.confirm(stored="the trace was stored")
                assert store.hung == 1, "a holder past its lease asks the store nothing more"
    finally:
        store.go.set()


async def test_a_confirm_that_lands_while_a_renewal_hangs_keeps_the_guard() -> None:
    """The hung renewal is judged by the lease as it stands, which the confirm has extended since it was sent."""
    store = _HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    try:
        async with asyncio.timeout(5):
            async with _guard(storage, clock) as held:
                await clock.waits()
                store.hanging = 1
                clock.advance_to(_EVERY_S)
                await until(lambda: store.hung == 1)
                await held.confirm(stored="nothing was stored")
                clock.advance_to(DEFAULT_JOB_LEASE_S)  # the hung renewal's bound, inside the lease the confirm extended
                await until(lambda: clock.waiting() == [DEFAULT_JOB_LEASE_S + _EVERY_S])
                await held.confirm(stored="the trace was stored")
    finally:
        store.go.set()


async def test_a_confirm_the_store_never_answers_refuses_the_write_once_the_lease_has_run_out() -> None:
    """The write waits for the guard to be confirmed, so a confirm waiting on the store for good would hold it there."""
    store = _HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    try:
        async with asyncio.timeout(5):
            async with _guard(storage, clock) as held:
                await clock.waits()
                store.hanging = 1
                confirming = asyncio.create_task(held.confirm(stored="nothing was stored"))
                await until(lambda: store.hung == 1)
                await clock.waits(2)
                clock.advance_to(DEFAULT_JOB_LEASE_S)
                with pytest.raises(ConflictError, match="its whole lease; nothing was stored"):
                    await confirming
    finally:
        store.go.set()


async def test_a_renewal_that_fails_once_is_tried_again_and_keeps_the_guard() -> None:
    """One failed renewal costs the holder nothing: the next, inside the lease, extends it."""

    class _FailingOnce(ClockedStore):
        failing = False

        def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
            """Read, failing the next read while told to."""
            if self.failing:
                self.failing = False
                raise RuntimeError("the store dropped the connection")
            return super().get_with_etag(doc_id, scope_id)

    store = _FailingOnce()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    async with _guard(storage, clock) as held:
        await clock.waits()
        taken = _expiry(storage)
        store.failing = True
        clock.advance_to(_EVERY_S)
        await until(lambda: not store.failing)
        await until(lambda: clock.waiting() == [2 * _EVERY_S])  # back to waiting for the next interval
        assert _expiry(storage) == taken
        clock.advance_to(2 * _EVERY_S)
        await until(lambda: _expiry(storage) > taken)
        await held.confirm(stored="nothing was stored")


async def test_a_release_the_store_never_answers_is_let_go_and_the_re_grade_ends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The re-grade has written everything; a store that never answers its release must not keep it from returning."""
    store = _HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)

    async def regrade() -> str:
        async with _guard(storage, clock):
            await clock.waits()
            store.hanging = 1
        return "returned"

    try:
        async with asyncio.timeout(5):
            ending = asyncio.create_task(regrade())
            await until(lambda: store.hung == 1)
            await until(lambda: clock.waiting() and clock.waiting()[-1] == pytest.approx(DEFAULT_JOB_LEASE_S))
            clock.advance_to(DEFAULT_JOB_LEASE_S)
            assert await ending == "returned"
        assert any(
            re.search(f"result={_RESULT} could not be released", record.getMessage()) for record in caplog.records
        )
    finally:
        store.go.set()
