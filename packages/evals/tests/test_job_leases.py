"""Job liveness lives on the job's record, as a lease: two processes over one store answer every job alike.

Two "processes" here are two launching hosts over one store — each with its own job manager and its own
:class:`~threetears.evals.kernel.JobLeases`, so its own holder id — which is what two processes sharing a database
are to the engine. Pinned:

- **A job another process runs reads running here**, and a cancel asked here reaches it: the request is written on
  the record and the holder ends the job ``cancelled`` at its next renewal.
- **A holder that stops renewing is lost once its lease lapses**: the first reader writes it lost, once, and every
  later read in either process answers from that write.
- **Fencing**: a holder whose record was written lost writes nothing more — its paid analysis is not stored, its
  run's progress write stops the run, and its ending does not overwrite the loss; a holder that finds its own lease
  lapsed at renewal writes itself lost and stops, and one whose renewals fail for a whole lease stops its job however
  long the writes before the stop take.
- **A graceful shutdown** writes every job its process holds lost at once, its cause the shutdown, lease released.
- **Store time**: a store offering a clock stamps and reads every lease; a clock with no zone is refused.
- **Old records**: a record that has not ended and carries no lease reads lost.
- **Scope**: another scope's job reads absent, on poll and on cancel.
- **Sweeps** are cancelled from another process, and a lapsed one launches no further arm.
- **One generation of a campaign at a time**: two processes racing a start both reach the claim of the campaign's
  generation slot; exactly one wins, and the other is refused naming the live attempt. A slot whose attempt has
  ended or lapsed is taken over.
- **The reclaim** writes lapsed runs lost and leaves any process's live one alone.
- **A holder's own writes keep its lease**: a run whose renewals all lose to its own progress writes keeps its lease
  and still hears a cancel from another process; an own write extends only a lease this process holds, never one the
  store's clock reads lapsed, and one whose clock read fails still lands.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from threetears.evals import kernel, schema
from threetears.evals.kernel import (
    ANALYSIS_JOB,
    ConflictError,
    RUN_JOB,
    SWEEP_JOB,
    EvalAnalysisAttempt,
    EvalStorage,
    EvalSweep,
    JobFenced,
    JobLeases,
    NotFoundError,
    StorageError,
    SweepArmRecord,
    ValidationFailedError,
)
from threetears.evals.kernel.job_leases import request_job_cancel
from threetears.evals.kernel.job_leases import require_held
from threetears.evals.kernel.job_leases import settle_job_record
from threetears.evals.kernel import job_leases
from threetears.evals.actions.render import render_job_status
from threetears.evals.ops import OpsHost, analyses_list, job_cancel, job_poll, run_job_id, run_launch
from threetears.evals.ops import LaunchArguments, SweepArguments, sweep_launch
from threetears.evals.ops.jobs import generation_key
from threetears.evals.ops import sweeps
from threetears.evals.run import EvalJobManager, LaunchGroup, start_run, sweep_abandoned_runs
from threetears.evals.schema import (
    DEFAULT_JOB_LEASE_S,
    JOB_LEASE_RENEWAL_FRACTION,
    EvalResult,
    EvalRun,
    JobLease,
    StoreConflict,
)
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.fixtures.toyhost.kind import TOY_SCRIPTS, ScriptedExtractionClient
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.ops_support import (
    TOYHOST_SCOPE,
    TOYHOST_SUBJECT,
    generate,
    launched_runs,
    ops_fixture,
    settled,
)
from packages.evals.tests.lease_support import (
    T0,
    ClockedStore,
    DrivenClock,
    driven_leases,
    held_extraction,
    launched_run,
    other_process,
    renewed_at,
    style_sweep,
    supplied_ids,
    until,
)
from packages.evals.tests.off_loop import off_loop

#: The sweep's arms, by their prompt style.
STYLES = ("terse", "standard", "verbose")


#: The cause a record whose process shut down reads lost with.
_SHUTDOWN = "process shut down"

#: How often a host's jobs renew their leases, on the lease a host keeps unless told otherwise.
_HOST_EVERY_S = DEFAULT_JOB_LEASE_S * JOB_LEASE_RENEWAL_FRACTION


class ZonelessClockStore(InMemoryDocumentStore):
    """A store whose clock answers a time with no zone, which names no instant."""

    def now(self) -> datetime:
        """A naive time."""
        return datetime(2026, 10, 10, 12, 0)


def _attempt(host: OpsHost, job_id: str) -> EvalAnalysisAttempt:
    attempt, _ = host.eval_host.storage.load_job_record(EvalAnalysisAttempt, job_id.rsplit(":", 1)[1], TOYHOST_SCOPE)
    assert attempt is not None
    return attempt


def _run(host: OpsHost, run_id: str) -> EvalRun:
    run, _ = host.eval_host.storage.load_job_record(EvalRun, run_id, TOYHOST_SCOPE)
    assert run is not None
    return run


async def _running_launch(host: OpsHost) -> tuple[str, str]:
    """Launch one arm on ``host`` and wait until its run reads running; the launch's job id and the run's id."""
    arguments = LaunchArguments(
        template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=[RUN_MODELS[0]]
    )
    (job,) = (await run_launch(host, arguments, TOYHOST_SCOPE)).jobs
    async with asyncio.timeout(10):
        while not (run_ids := (await job_poll(host, job.job_id, TOYHOST_SCOPE)).run_ids):
            await asyncio.sleep(0.01)
        while (await job_poll(host, run_job_id(run_ids[0]), TOYHOST_SCOPE)).status != "running":
            await asyncio.sleep(0.01)
    return job.job_id, run_ids[0]


async def _running_run(host: OpsHost) -> str:
    """Launch one arm on ``host`` and wait until its run reads running; the run's id."""
    return (await _running_launch(host))[1]


class _Heard:
    """What a holder's process told anyone about its runs: each run-end hook call, and each broadcast."""

    def __init__(self) -> None:
        """Start with nothing heard."""
        self.ends: list[tuple[str, str]] = []
        self.broadcasts: list[tuple[str, dict[str, Any]]] = []

    async def run_end(self, run_id: str, scope_id: str, status: str) -> None:
        """The run-end hook: record the run and the status."""
        self.ends.append((run_id, status))

    def broadcast(self, run_id: str, payload: dict[str, Any]) -> None:
        """The progress broadcast: record it."""
        self.broadcasts.append((run_id, payload))


def _heard(host: OpsHost) -> tuple[OpsHost, _Heard]:
    """``host`` with a run-end hook and a broadcast that record what its process says about its runs."""
    heard = _Heard()
    launch = dataclasses.replace(host.launch, on_run_end=heard.run_end, on_job_progress=heard.broadcast)
    return dataclasses.replace(host, launch=launch), heard


# =============================================================================
# Another process's job: running there, cancelled from there
# =============================================================================


async def test_a_generation_another_process_runs_reads_running_and_is_cancelled_from_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    # Time is the test's, so the holder stays live by every count while the other process acts: a `lost` read here could
    # only be the other process ending the job itself.
    store = ClockedStore()
    clock = driven_leases(monkeypatch, store)
    holder = off_loop(ops_fixture, gate=gate, store=store)
    elsewhere = other_process(holder.host)
    (job,) = (await generate(holder.host, holder.campaign.id, TOYHOST_SCOPE)).jobs
    await asyncio.sleep(0)

    polled = await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)
    assert (polled.state, polled.done) == ("running", False), "the other process reads the holder's live job"

    asked = await job_cancel(elsewhere, job.job_id, TOYHOST_SCOPE, reason="stop it from over here")
    # request-then-converge: the holder ends it at its next renewal, and the other process never ends it itself
    assert asked.state == "running", f"the other process's cancel reads {asked.state!r}"
    clock.advance_to(_HOST_EVERY_S)
    ended = await settled(elsewhere, job.job_id)

    assert (ended.state, ended.status) == ("cancelled", "cancelled")
    attempt = off_loop(_attempt, holder.host, job.job_id)
    assert attempt.cancel_request_reason == "stop it from over here" and attempt.lost is None
    assert not gate.is_set(), "the holder stopped it while it was held, not after it finished"


async def test_a_run_another_process_runs_is_cancelled_from_there_with_its_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held_extraction(monkeypatch)
    store = ClockedStore()
    clock = driven_leases(monkeypatch, store)
    holder = off_loop(ops_fixture, store=store)
    elsewhere = other_process(holder.host)
    run_id = await _running_run(holder.host)

    before = await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)
    assert before.state == "running" and "cancel_requested_at" not in before.model_dump(), "no cancel was asked"
    # The first cancel, heard at the holder's next renewal, lets the cells in flight finish: held, they keep the run
    # running. The second, a later request on the record, is heard too and cuts them.
    await job_cancel(elsewhere, run_job_id(run_id), TOYHOST_SCOPE, reason="wrong template")
    await renewed_at(clock, _HOST_EVERY_S)
    assert holder.host.launch.job_leases.delivered(run_id) is not None, "the holder heard it"
    draining = await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)
    assert (draining.state, draining.cancel_requested_at) == ("running", T0.isoformat()), (
        "the first drains, and says so"
    )
    assert f"cancel asked: {T0.isoformat()}, still stopping" in render_job_status(draining).splitlines()
    await job_cancel(elsewhere, run_job_id(run_id), TOYHOST_SCOPE, reason="wrong template")
    clock.advance_to(2 * _HOST_EVERY_S)
    ended = await settled(elsewhere, run_job_id(run_id))

    assert (ended.state, ended.status) == ("cancelled", "cancelled")
    assert ended.cancel_requested_at == (T0 + timedelta(seconds=_HOST_EVERY_S)).isoformat(), "the latest request's"
    assert "cancel asked" not in render_job_status(ended)
    assert ended.detail is not None and "wrong template" in ended.detail
    assert off_loop(_run, holder.host, run_id).lost is None


# =============================================================================
# A holder that stops renewing: lost after its lease, written once, and fenced
# =============================================================================


async def test_a_holder_that_stops_renewing_reads_lost_after_its_lease_and_the_loss_is_written_once() -> None:
    gate = asyncio.Event()
    store = ClockedStore()
    holder = off_loop(ops_fixture, gate=gate, store=store)  # a 60s lease: no renewal comes due while the test runs
    elsewhere = other_process(holder.host)
    (job,) = (await generate(holder.host, holder.campaign.id, TOYHOST_SCOPE)).jobs
    await asyncio.sleep(0)
    assert (await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)).state == "running"

    store.at = T0 + timedelta(seconds=59)
    assert (await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)).state == "running", "inside its lease"

    store.at = T0 + timedelta(seconds=61)
    lost = await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)
    assert (lost.state, lost.status, lost.done) == ("lost", "cancelled", True)
    assert lost.detail is not None and holder.host.launch.job_leases.holder_id in lost.detail
    written = off_loop(_attempt, holder.host, job.job_id).lost
    assert written is not None and written.at == store.at.isoformat()

    store.at = T0 + timedelta(seconds=90)
    again = await job_poll(holder.host, job.job_id, TOYHOST_SCOPE)
    assert again.state == "lost", "the holder's own process reads what the other one wrote"
    assert off_loop(_attempt, holder.host, job.job_id).lost == written, "the loss is written once, never recomputed"
    attempt_id = job.job_id.rsplit(":", 1)[1]
    record, wrote = off_loop(settle_job_record, holder.host.eval_host.storage, ANALYSIS_JOB, attempt_id, TOYHOST_SCOPE)
    assert record is not None and wrote is False

    # Fenced: the holder, released, finds its record lost and stores nothing — not its analysis, not its ending.
    gate.set()
    await until(lambda: not holder.host.launch.job_manager.is_task_active(attempt_id))
    assert off_loop(analyses_list, holder.host.eval_host, holder.campaign.id, TOYHOST_SCOPE).analyses == []
    attempt = off_loop(_attempt, holder.host, job.job_id)
    assert (attempt.outcome, attempt.lost) == ("cancelled", written)


class LostOnStoreStore(ClockedStore):
    """Writes a running generation's attempt lost — as another process's reader would — once its analysis is stored.

    The race a check before storing cannot close: the holder found its attempt held, stored its paid analysis, and
    only then did the lease lapse and a reader write the loss.
    """

    def __init__(self) -> None:
        """Lose nothing until told to."""
        super().__init__()
        self.lose_next = False

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Write; then, for an analysis while told to, lapse the clock past the lease and settle every attempt."""
        super().upsert(document, if_match=if_match, create_only=create_only)
        if self.lose_next and document.get("doc_type") == "eval_analysis":
            self.lose_next = False
            self.at = self.at + timedelta(seconds=61)
            storage = EvalStorage(self)
            scope_id = str(document["scope_id"])
            for attempt in storage.list_analysis_attempts_by_campaign(str(document["campaign_id"]), scope_id):
                settle_job_record(storage, ANALYSIS_JOB, attempt.id, scope_id)


async def test_a_generation_whose_attempt_is_lost_while_it_stores_withdraws_what_it_stored() -> None:
    # The toy document's one claim is durable, so each stored analysis mints an insight.
    store = LostOnStoreStore()
    fixture = off_loop(ops_fixture, store=store)
    storage = fixture.host.eval_host.storage
    (first,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    assert (await settled(fixture.host, first.job_id)).state == "completed"
    (kept,) = off_loop(analyses_list, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE).analyses
    ledger = off_loop(storage.query_insights, TOYHOST_SCOPE)
    assert ledger and all(insight.source_analysis_id == kept.id for insight in ledger)

    store.lose_next = True
    (second,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    attempt_id = second.job_id.rsplit(":", 1)[1]
    await until(lambda: not fixture.host.launch.job_manager.is_task_active(attempt_id))

    assert (await job_poll(fixture.host, second.job_id, TOYHOST_SCOPE)).state == "lost"
    analyses = off_loop(analyses_list, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE).analyses
    assert [analysis.id for analysis in analyses] == [kept.id], "the lost attempt keeps no analysis"
    assert off_loop(storage.query_insights, TOYHOST_SCOPE) == ledger, (
        "the insights it restated are put back as they stood"
    )


class UnwithdrawableStore(LostOnStoreStore):
    """Loses the attempt as :class:`LostOnStoreStore` does, and then refuses to delete any analysis."""

    def delete(self, doc_id: str, scope_id: str) -> bool:
        """Refuse an analysis's delete, as a store fault would; delete anything else."""
        stored = self.get(doc_id, scope_id)
        if stored is not None and stored.get("doc_type") == "eval_analysis":
            raise RuntimeError("the store refused the delete")
        return super().delete(doc_id, scope_id)


async def test_a_withdrawal_that_fails_is_not_reported_as_done(caplog: pytest.LogCaptureFixture) -> None:
    """The fence said the analysis "and its insights were withdrawn" when the withdrawal had failed part-way."""
    store = UnwithdrawableStore()
    fixture = off_loop(ops_fixture, store=store)
    store.lose_next = True
    (job,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    attempt_id = job.job_id.rsplit(":", 1)[1]
    with caplog.at_level("WARNING"):
        await until(lambda: not fixture.host.launch.job_manager.is_task_active(attempt_id))

    assert (await job_poll(fixture.host, job.job_id, TOYHOST_SCOPE)).state == "lost"
    (left,) = off_loop(analyses_list, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE).analyses
    stopped = [record.getMessage() for record in caplog.records if "stopped:" in record.getMessage()]
    assert stopped and "were withdrawn" not in stopped[0], stopped
    assert "withdrawing what it stored failed part-way (RuntimeError: the store refused the delete)" in stopped[0]
    assert f"analysis '{left.id}' may still be stored" in stopped[0]


async def test_a_holder_whose_own_lease_lapsed_writes_itself_lost_at_renewal_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    store = ClockedStore()
    clock = driven_leases(monkeypatch)  # the store's time is set by hand: it runs ahead of the holder's
    holder = off_loop(ops_fixture, gate=gate, store=store)
    (job,) = (await generate(holder.host, holder.campaign.id, TOYHOST_SCOPE)).jobs
    attempt_id = job.job_id.rsplit(":", 1)[1]
    await asyncio.sleep(0)

    await clock.waits()
    store.at = T0 + timedelta(seconds=DEFAULT_JOB_LEASE_S)  # its lease has run out by the store's time
    clock.advance_to(_HOST_EVERY_S)
    await until(lambda: not holder.host.launch.job_manager.is_task_active(attempt_id))

    attempt = off_loop(_attempt, holder.host, job.job_id)
    assert attempt.outcome == "cancelled" and attempt.lost is not None
    assert "lapsed" in attempt.lost.cause and attempt.error == f"lost: {attempt.lost.cause}", (
        "the cancelled generation's own ending did not overwrite the loss"
    )
    assert not gate.is_set()


async def test_a_run_whose_record_was_written_lost_elsewhere_stops_at_its_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = held_extraction(monkeypatch)
    store = ClockedStore()
    holder, heard = _heard(off_loop(ops_fixture, store=store).host)
    elsewhere = other_process(holder)
    run_id = await _running_run(holder)
    assert (await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)).state == "running"

    store.at = T0 + timedelta(seconds=61)
    lost = await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)
    assert (lost.state, lost.status) == ("lost", "cancelled")
    written = off_loop(_run, holder, run_id)
    assert written.completeness is not None, "the loss reconstructed what the run delivered"
    heard.broadcasts.clear()

    store.at = T0 + timedelta(seconds=75)  # the holder's own ending would be stamped later than the loss
    gate.set()
    await until(lambda: not holder.launch.job_manager.is_active(run_id))
    after = off_loop(_run, holder, run_id)
    assert (after.status, after.lost, after.completeness) == ("cancelled", written.lost, written.completeness), (
        "the fenced run wrote nothing more: not its progress, its completeness or its ending"
    )
    assert (after.completed_at, after.cancellation_reason) == (written.completed_at, written.cancellation_reason), (
        "the loss's own ending stands: its time and its reason"
    )
    assert heard.ends == [] and heard.broadcasts == [], "the process that lost the run told nobody it ended"


async def test_a_lost_run_cancelled_by_its_old_holder_keeps_the_loss(monkeypatch: pytest.MonkeyPatch) -> None:
    """The holder's operator cancels a run another process already wrote lost: the cancel's ending is refused."""
    held_extraction(monkeypatch)
    store = ClockedStore()
    holder, heard = _heard(off_loop(ops_fixture, store=store).host)
    elsewhere = other_process(holder)
    run_id = await _running_run(holder)
    store.at = T0 + timedelta(seconds=61)
    assert (await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)).state == "lost"
    written = off_loop(_run, holder, run_id)
    heard.broadcasts.clear()

    # Twice: the first lets the cells in flight finish, the second cuts them.
    assert holder.launch.job_manager.cancel_job(run_id, reason="operator said stop")
    assert holder.launch.job_manager.cancel_job(run_id, reason="operator said stop")
    await until(lambda: not holder.launch.job_manager.is_active(run_id))

    after = off_loop(_run, holder, run_id)
    assert (after.completed_at, after.cancellation_reason, after.lost) == (
        written.completed_at,
        written.cancellation_reason,
        written.lost,
    )
    assert after.cancellation_reason is not None and after.cancellation_reason.startswith("lost: ")
    assert heard.ends == [] and heard.broadcasts == []


class RenewalRefusingStore(ClockedStore):
    """A clocked store that refuses, once told to, every write moving a record's lease and no other.

    The writes moving a lease are its renewals and the holder's own writes of its record, each of which extends it. A
    store a holder cannot renew through while the store's clock has not reached the lease's expiry: no reader
    writes the loss yet, so only the holder's own count can tell it its lease is gone.

    ``doc_type`` narrows the refusal to the records of that type, so a job holding records of other types (a run's
    launch) keeps renewing them, and only the narrowed record's own count can stop it.
    """

    def __init__(self, *, doc_type: str | None = None) -> None:
        """Start accepting every write; refuse, once told to, the lease moves of every record or of ``doc_type``'s."""
        super().__init__()
        self.refusing = False
        self.doc_type = doc_type

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a write that moves a stored record's lease while refusing; write anything else."""
        refused_type = self.doc_type is None or document.get("doc_type") == self.doc_type
        if self.refusing and refused_type and document.get("lease") is not None:
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and stored.get("lease") != document["lease"]:
                raise RuntimeError("the store refused the renewal")
        super().upsert(document, if_match=if_match, create_only=create_only)

    def refuse_from(self, at: datetime) -> None:
        """Start refusing, then move the clock to ``at``: in that order, so a renewal landing between the two
        writes the lease it already had, and no renewal lands a lease extended from ``at`` unrefused."""
        self.refusing = True
        self.at = at


def _results(host: OpsHost, run_id: str) -> list[EvalResult]:
    return off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)


async def test_a_holder_whose_run_was_written_lost_elsewhere_writes_no_result_rows_into_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its cells were in flight when another process wrote the run lost; they finish, and none is stored."""
    gate = held_extraction(monkeypatch)
    store = ClockedStore()
    holder = off_loop(ops_fixture, store=store).host
    run_id = await _running_run(holder)
    store.at = T0 + timedelta(seconds=61)
    assert (await job_poll(other_process(holder), run_job_id(run_id), TOYHOST_SCOPE)).state == "lost"
    written = off_loop(_run, holder, run_id)

    gate.set()
    await until(lambda: not holder.launch.job_manager.is_active(run_id))

    assert _results(holder, run_id) == [], "the lost run took no row from the holding it was lost by"
    assert off_loop(_run, holder, run_id) == written, "nor any other write"


async def test_a_graceful_shutdown_s_cancelled_cells_write_no_rows_into_the_run_it_wrote_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shutdown writes the run lost, then cancels it: the cells it cancels mid-flight are not the run's."""
    held_extraction(monkeypatch)
    holder = off_loop(ops_fixture).host
    run_id = await _running_run(holder)

    await holder.launch.job_manager.shutdown()

    run = off_loop(_run, holder, run_id)
    assert run.lost is not None and run.lost.cause == _SHUTDOWN
    assert _results(holder, run_id) == [], "no cancelled row landed in the run written lost"


async def test_an_operator_cancel_still_records_the_cells_it_cut_short(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run cancelled on purpose is not lost: the cells the cancel cut short are recorded, with what they spent. The
    first cancel lets the cells in flight finish; the second cuts them."""
    held_extraction(monkeypatch)
    holder = off_loop(ops_fixture).host
    run_id = await _running_run(holder)

    assert holder.launch.job_manager.cancel_job(run_id, reason="operator said stop")
    assert holder.launch.job_manager.cancel_job(run_id, reason="operator said stop")
    await until(lambda: not holder.launch.job_manager.is_active(run_id))

    run = off_loop(_run, holder, run_id)
    assert (run.status, run.lost) == ("cancelled", None)
    rows = _results(holder, run_id)
    assert rows and {row.termination for row in rows} == {"cancelled"}, rows


async def test_a_holding_whose_run_was_taken_up_at_a_later_epoch_writes_nothing_more_into_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run's lease passed to a later holding while its cells ran: none of them, nor anything else, is written."""
    gate = held_extraction(monkeypatch)
    holder = off_loop(ops_fixture).host
    run_id = await _running_run(holder)
    storage = holder.eval_host.storage
    stored, etag = off_loop(_stored_run, storage, run_id)
    later = JobLease(
        holder="the-later-holding", expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(), epoch=1
    )
    off_loop(storage.save_eval_run, stored.model_copy(update={"lease": later}), if_match=etag)
    taken_up = off_loop(_run, holder, run_id)

    gate.set()
    await until(lambda: not holder.launch.job_manager.is_active(run_id))

    assert _results(holder, run_id) == [], "no cell of the superseded holding was stored"
    assert off_loop(_run, holder, run_id) == taken_up, "nor its progress, its completeness or its ending"


async def test_a_shutdown_of_a_holding_whose_run_was_taken_up_at_a_later_epoch_leaves_the_run_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The superseded holder shuts down: it writes neither the loss nor its own ending over the newer holding's run."""
    held_extraction(monkeypatch)
    holder = off_loop(ops_fixture).host
    run_id = await _running_run(holder)
    storage = holder.eval_host.storage
    stored, etag = off_loop(_stored_run, storage, run_id)
    later = JobLease(
        holder="the-later-holding", expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(), epoch=1
    )
    off_loop(storage.save_eval_run, stored.model_copy(update={"lease": later}), if_match=etag)
    taken_up = off_loop(_run, holder, run_id)

    await holder.launch.job_manager.shutdown()

    after = off_loop(_run, holder, run_id)
    assert (after.status, after.lease, after.lost) == ("running", later, None), "the run is still the newer holding's"
    assert (after.completed_at, after.cancellation_reason, after.completeness) == (None, None, None)
    assert after == taken_up, "nothing at all was written over it"
    assert _results(holder, run_id) == [], "no cancelled row of the superseded holding was stored"


async def test_a_run_whose_renewals_fail_for_a_whole_lease_is_stopped_and_writes_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = held_extraction(monkeypatch)
    # Only the run's lease is refused: its launch keeps renewing. Refusing both would race the launch's count against the
    # run's, and a launch expired before its run cancels the run while the run still holds its lease by its own count —
    # so the run rightly writes its own `cancelled`, and its own expiry goes untested.
    store = RenewalRefusingStore(doc_type="eval_run")
    clock = driven_leases(monkeypatch)
    holder, heard = _heard(off_loop(ops_fixture, store=store).host)
    elsewhere = other_process(holder)
    run_id = await _running_run(holder)
    store.refuse_from(T0 + timedelta(seconds=0.1))  # inside the lease by the store's clock, for the whole test
    heard.broadcasts.clear()

    for interval in (1, 2):
        await renewed_at(clock, interval * _HOST_EVERY_S)
        assert holder.launch.job_manager.is_active(run_id), "two failed renewals cost it nothing"
    clock.advance_to(DEFAULT_JOB_LEASE_S)
    await until(lambda: not holder.launch.job_manager.is_active(run_id))

    assert not gate.is_set(), "the holder stopped spending, rather than running on past its lease"
    run = off_loop(_run, holder, run_id)
    assert (run.status, run.lost) == ("running", None), "it wrote no ending of its own: it no longer held the run"
    assert heard.ends == [] and heard.broadcasts == []
    store.refusing = False
    store.at = T0 + timedelta(seconds=DEFAULT_JOB_LEASE_S + 1)
    lost = await job_poll(elsewhere, run_job_id(run_id), TOYHOST_SCOPE)
    assert (lost.state, lost.status) == ("lost", "cancelled"), "the next reader writes the loss, as for any lapse"


async def test_a_generation_whose_renewals_fail_for_a_whole_lease_is_stopped_before_its_paid_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = asyncio.Event()
    store = RenewalRefusingStore()
    clock = driven_leases(monkeypatch)
    fixture = off_loop(ops_fixture, gate=gate, store=store)
    (job,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    attempt_id = job.job_id.rsplit(":", 1)[1]
    await asyncio.sleep(0)
    store.refuse_from(T0 + timedelta(seconds=0.1))

    for interval in (1, 2):
        await renewed_at(clock, interval * _HOST_EVERY_S)
        assert fixture.host.launch.job_manager.is_task_active(attempt_id), "two failed renewals cost it nothing"
    clock.advance_to(DEFAULT_JOB_LEASE_S)
    await until(lambda: not fixture.host.launch.job_manager.is_task_active(attempt_id))

    assert not gate.is_set() and all(not writer.calls for writer in fixture.writers), "no call was paid for"
    attempt = off_loop(_attempt, fixture.host, job.job_id)
    assert (attempt.outcome, attempt.lost) == ("running", None), (
        "it wrote no ending of its own, though the store took every write but one moving its lease: it no longer "
        "held the attempt"
    )
    assert off_loop(analyses_list, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE).analyses == []
    store.refusing = False
    store.at = T0 + timedelta(seconds=DEFAULT_JOB_LEASE_S + 1)
    lost = await job_poll(other_process(fixture.host), job.job_id, TOYHOST_SCOPE)
    assert (lost.state, lost.status) == ("lost", "cancelled"), "the next reader writes the loss, as for any lapse"


class HeldFaultRenewalRefusingStore(RenewalRefusingStore):
    """A renewal-refusing store that, while refusing, holds a write adding to a record's faults until released."""

    def __init__(self) -> None:
        """Hold fault writes until :attr:`release` is set, noting in :attr:`fault_held` that one is."""
        super().__init__()
        self.fault_held = threading.Event()
        self.release = threading.Event()

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Hold a write adding a fault while refusing; then write it as the renewal-refusing store does."""
        if self.refusing:
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and stored.get("faults") != document.get("faults"):
                self.fault_held.set()
                assert self.release.wait(10), "the test never released the fault write"
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_job_whose_lease_lapsed_is_stopped_though_the_writes_before_its_stop_outlast_its_renewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An expiry lets go of the job's record before it writes why the job stopped, so with nothing else held the
    renewer's next wake finds nothing held — while that write is still running.

    A renewer that exited then cancelled every renewal task it started, the expiring one among them, mid-write, and
    the job was never stopped. The stop comes regardless: a store slower than one renewal interval must not leave
    the job spending past the lease it gave up.
    """
    gate = asyncio.Event()
    store = HeldFaultRenewalRefusingStore()
    clock = driven_leases(monkeypatch)
    fixture = off_loop(ops_fixture, gate=gate, store=store)
    (job,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    attempt_id = job.job_id.rsplit(":", 1)[1]
    await asyncio.sleep(0)
    store.refuse_from(T0 + timedelta(seconds=0.1))

    try:
        for interval in (1, 2):
            await renewed_at(clock, interval * _HOST_EVERY_S)
        clock.advance_to(DEFAULT_JOB_LEASE_S)
        await until(store.fault_held.is_set)
        clock.advance_to(DEFAULT_JOB_LEASE_S + _HOST_EVERY_S)  # the renewer's next wake: nothing is held any more
        await asyncio.sleep(0.05)
        assert fixture.host.launch.job_manager.is_task_active(attempt_id), "the write before its stop is still held"
    finally:
        store.release.set()
    await until(lambda: not fixture.host.launch.job_manager.is_task_active(attempt_id))

    assert not gate.is_set() and all(not writer.calls for writer in fixture.writers), "no call was paid for"


class LeasedWriteRefusingStore(ClockedStore):
    """A clocked store that fails, once told to, every write of a stored record carrying a lease, and no other.

    A store a job's process cannot reach for its own records for a whole lease: its renewals fail, and so do the
    job's own writes of its record, which would otherwise extend the lease as they landed.
    """

    def __init__(self) -> None:
        """Start accepting every write."""
        super().__init__()
        self.refusing = False

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Fail a write over a stored record carrying a lease while refusing; write anything else."""
        if self.refusing and not create_only:
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and stored.get("lease") is not None:
                raise RuntimeError("the store failed the write")
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_sweep_whose_store_fails_its_writes_for_a_whole_lease_writes_nothing_more_and_launches_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held_extraction(monkeypatch)  # its first arm runs until the sweep has let go
    store = LeasedWriteRefusingStore()
    holder = off_loop(
        _sweeping_host, store, job_lease_s=0.9
    )  # not 0.3: its first arm must be running before a loaded loop can lapse the lease
    (job,) = (await sweep_launch(holder, _three_arm_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    sweep_id = job.job_id.removeprefix("sweep:")
    await _first_arm_running(holder, job.job_id)
    store.at = T0 + timedelta(seconds=0.1)
    store.refusing = True

    await until(lambda: not holder.launch.job_manager.is_task_active(sweep_id), timeout=5)

    sweep, _ = off_loop(holder.eval_host.storage.load_job_record, EvalSweep, sweep_id, TOYHOST_SCOPE)
    assert sweep is not None and (sweep.outcome, sweep.lost) == ("running", None), (
        "it wrote no cancelled ending of its own once its lease lapsed by its own count"
    )
    assert len(off_loop(holder.eval_host.storage.query_eval_runs, TOYHOST_SCOPE)) == 1, "it launched no further arm"


class SlotClaimFailingStore(InMemoryDocumentStore):
    """Fails the claim's read of a campaign's generation slot — its second read; the first is the early refusal."""

    def __init__(self) -> None:
        """Count the slot's reads."""
        super().__init__()
        self.slot_reads = 0

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Read, failing the second read of a generation slot."""
        if doc_id.startswith("generation-slot:"):
            self.slot_reads += 1
            if self.slot_reads == 2:
                raise RuntimeError("the store dropped the connection")
        return super().get_with_etag(doc_id, scope_id)


async def test_a_start_whose_slot_claim_fails_ends_its_attempt_and_releases_its_client() -> None:
    fixture = off_loop(ops_fixture, store=SlotClaimFailingStore())

    with pytest.raises(RuntimeError, match="dropped the connection"):
        await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)

    (attempt,) = off_loop(
        fixture.host.eval_host.storage.list_analysis_attempts_by_campaign, fixture.campaign.id, TOYHOST_SCOPE
    )
    assert attempt.outcome == "failed" and attempt.error is not None
    assert "generation slot could not be claimed" in attempt.error, "nothing is left reading running"
    assert fixture.writers == [], "the start built no client: that is its job's"


class AttemptRefusingStore(InMemoryDocumentStore):
    """Refuses every write of a generation's attempt record."""

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse an attempt record; write anything else."""
        if document.get("doc_type") == "eval_analysis_attempt":
            raise RuntimeError("the store refused the attempt")
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_start_whose_attempt_cannot_be_written_starts_nothing() -> None:
    fixture = off_loop(ops_fixture, store=AttemptRefusingStore())

    with pytest.raises(StorageError, match="refused the attempt"):
        await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)

    assert fixture.writers == [], "no client was built"
    assert fixture.host.launch.job_manager.active_task_ids(generation_key(fixture.campaign.id, TOYHOST_SCOPE)) == []


# =============================================================================
# Graceful shutdown
# =============================================================================


async def test_a_graceful_shutdown_writes_every_held_job_lost_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    held_extraction(monkeypatch)
    gate = asyncio.Event()
    store = ClockedStore()
    fixture = off_loop(ops_fixture, gate=gate, store=store)
    holder, heard = _heard(fixture.host)
    elsewhere = other_process(holder)
    (generation,) = (await generate(holder, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    launch_id, run_id = await _running_launch(holder)
    heard.broadcasts.clear()

    store.at = T0 + timedelta(seconds=5)
    await holder.launch.job_manager.shutdown()

    for job_id in (generation.job_id, run_job_id(run_id), launch_id):
        status = await job_poll(elsewhere, job_id, TOYHOST_SCOPE)
        assert (status.state, status.detail) == ("lost", _SHUTDOWN), job_id
    assert off_loop(_attempt, holder, generation.job_id).lease is None, "the lease was released"
    run = off_loop(_run, holder, run_id)
    assert run.lease is None
    # What a shutdown writes is the loss, stamped in the store's time as it shut down; the runs' own
    # cancelled endings, written as they unwind, are refused, and nobody is told they ended.
    assert (run.status, run.completed_at, run.cancellation_reason) == (
        "cancelled",
        store.at.isoformat(),
        f"lost: {_SHUTDOWN}",
    )
    assert heard.ends == [] and heard.broadcasts == []


# =============================================================================
# Store time
# =============================================================================


async def test_a_store_offering_a_clock_stamps_every_lease_in_its_time() -> None:
    gate = asyncio.Event()
    holder = off_loop(ops_fixture, gate=gate, store=ClockedStore())
    (job,) = (await generate(holder.host, holder.campaign.id, TOYHOST_SCOPE)).jobs

    lease = off_loop(_attempt, holder.host, job.job_id).lease
    assert lease == JobLease(
        holder=holder.host.launch.job_leases.holder_id, expires_at=(T0 + timedelta(seconds=60)).isoformat()
    )
    gate.set()
    await settled(holder.host, job.job_id)


def test_a_store_without_a_clock_is_read_on_this_process_clock_and_a_zoneless_clock_is_refused() -> None:
    before = datetime.now(UTC)
    assert before <= EvalStorage(InMemoryDocumentStore()).store_time() <= datetime.now(UTC)
    assert EvalStorage(ClockedStore()).store_time() == T0
    with pytest.raises(StorageError, match="no zone"):
        EvalStorage(ZonelessClockStore()).store_time()


def test_storage_given_a_clock_reads_it_where_the_store_keeps_none_and_the_store_s_where_it_keeps_one() -> None:
    later = T0 + timedelta(hours=1)
    given = EvalStorage(InMemoryDocumentStore(), clock=lambda: later)
    assert (given.store_time(), given.clock()) == (later, later)
    assert EvalStorage(ClockedStore(), clock=lambda: later).store_time() == T0, "every process reads the store's clock"
    with pytest.raises(StorageError, match="this storage's clock answered .* no zone"):
        EvalStorage(InMemoryDocumentStore(), clock=lambda: datetime(2026, 1, 1)).store_time()


def test_storage_given_no_clock_hands_out_this_process_s() -> None:
    before = datetime.now(UTC)
    assert before <= EvalStorage(InMemoryDocumentStore()).clock() <= datetime.now(UTC)


def test_leases_given_an_id_source_name_their_holder_from_it_and_stamp_on_the_storage_clock() -> None:
    ids, handed = supplied_ids()
    leases = JobLeases(EvalStorage(InMemoryDocumentStore(), clock=lambda: T0), lease_s=30.0, ids=ids)
    assert leases.holder_id == str(handed[0]) and len(handed) == 1
    assert leases.grant() == JobLease(holder=str(handed[0]), expires_at=(T0 + timedelta(seconds=30)).isoformat())


def test_leases_given_no_id_source_mint_a_fresh_uuid7_holder() -> None:
    minted = {JobLeases(EvalStorage(InMemoryDocumentStore())).holder_id for _ in range(2)}
    assert len(minted) == 2 and all(uuid.UUID(holder).version == 7 for holder in minted)


def test_storage_hands_on_a_supplied_clock_s_every_reading_in_utc_and_refuses_one_with_no_zone() -> None:
    ahead = T0.astimezone(timezone(timedelta(hours=5)))
    given = EvalStorage(InMemoryDocumentStore(), clock=lambda: ahead)
    assert (given.clock(), given.clock().utcoffset(), given.clock().isoformat()) == (T0, timedelta(0), T0.isoformat())
    zoneless = EvalStorage(InMemoryDocumentStore(), clock=lambda: datetime(2026, 1, 1))
    with pytest.raises(StorageError, match="this storage's clock answered 2026-01-01T00:00:00, a time with no zone"):
        zoneless.clock()


def _store_at_t0() -> EvalStorage:
    storage = EvalStorage(InMemoryDocumentStore(), clock=lambda: T0)
    storage.save_template(toyhost_template())
    return storage


async def test_a_run_prepared_into_a_group_its_caller_built_is_stamped_and_named_by_the_host() -> None:
    ids, handed = supplied_ids()
    launch, _client = toyhost_launch_host(storage=off_loop(_store_at_t0), ids=ids)
    # Built the way a host composing its own launch builds one: from no host's sources at all.
    group = LaunchGroup(candidate_models=[RUN_MODELS[0]])
    try:
        (run,) = await start_run(
            launch,
            template_id=toyhost_template().id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            k_runs=1,
            scope_id=TOYHOST_SCOPE,
            launch_group=group,
        )
    finally:
        await group.abandon()

    assert run.id in {str(minted) for minted in handed}
    assert run.created_at == T0.isoformat()


def test_a_launch_group_given_no_ids_mints_a_fresh_uuid7() -> None:
    assert uuid.UUID(LaunchGroup(candidate_models=[RUN_MODELS[0]]).id).version == 7


async def test_a_launch_through_a_host_given_a_clock_and_ids_stores_its_run_with_them() -> None:
    ids, handed = supplied_ids()

    launch, _client = toyhost_launch_host(storage=off_loop(_store_at_t0), ids=ids)
    host = OpsHost(launch=launch)
    arguments = LaunchArguments(
        template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=[RUN_MODELS[0]], k_runs=1
    )

    (run_id,) = await launched_runs(host, await run_launch(host, arguments, TOYHOST_SCOPE))

    run = off_loop(_run, host, run_id)
    supplied = {str(minted) for minted in handed}
    assert {run.id, run.launch_group_id, launch.job_leases.holder_id} <= supplied
    assert len({run.id, run.launch_group_id, launch.job_leases.holder_id}) == 3
    assert (run.created_at, run.completed_at) == (T0.isoformat(), T0.isoformat())
    assert run.lease is not None and run.lease.holder == launch.job_leases.holder_id


async def test_a_sweep_through_a_host_given_a_clock_and_ids_launches_its_arms_with_them() -> None:
    ids, handed = supplied_ids()
    launch, _client = toyhost_launch_host(storage=off_loop(_store_at_t0), ids=ids)
    host = OpsHost(launch=launch)

    (job,) = (await sweep_launch(host, _interleaved_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs

    assert (await settled(host, job.job_id)).state == "completed"
    sweep, _ = off_loop(
        host.eval_host.storage.load_job_record, EvalSweep, job.job_id.removeprefix("sweep:"), TOYHOST_SCOPE
    )
    assert sweep is not None and sweep.launch_group_id in {str(minted) for minted in handed}
    runs = [off_loop(_run, host, arm.run_id) for arm in sweep.arms if arm.run_id is not None]
    assert len(runs) == len(STYLES)
    for run in runs:
        assert run.id in {str(minted) for minted in handed} and run.launch_group_id == sweep.launch_group_id
        assert (run.created_at, run.completed_at) == (T0.isoformat(), T0.isoformat())


async def test_a_launch_through_a_host_given_neither_stamps_now_and_mints_fresh_ids() -> None:
    def store() -> EvalStorage:
        storage = EvalStorage(InMemoryDocumentStore())
        storage.save_template(toyhost_template())
        return storage

    launch, _client = toyhost_launch_host(storage=off_loop(store))
    host = OpsHost(launch=launch)
    arguments = LaunchArguments(
        template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=[RUN_MODELS[0]], k_runs=1
    )
    before = datetime.now(UTC)

    (run_id,) = await launched_runs(host, await run_launch(host, arguments, TOYHOST_SCOPE))

    run = off_loop(_run, host, run_id)
    assert run.completed_at is not None
    assert before <= datetime.fromisoformat(run.created_at) <= datetime.fromisoformat(run.completed_at)
    assert datetime.fromisoformat(run.completed_at) <= datetime.now(UTC)
    assert run.launch_group_id is not None
    assert {uuid.UUID(minted).version for minted in (run.id, run.launch_group_id)} == {7}


def test_a_lease_must_last_some_time() -> None:
    with pytest.raises(ValueError, match="lease_s must be positive"):
        JobLeases(EvalStorage(InMemoryDocumentStore()), lease_s=0)
    fixture = ops_fixture()
    with pytest.raises(ValueError, match="lease_s must be positive"):
        dataclasses.replace(fixture.host.launch, job_lease_s=-1.0)


# =============================================================================
# Records written before leases
# =============================================================================


async def test_a_run_not_ended_with_no_lease_reads_lost_and_cannot_be_cancelled() -> None:
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    run = off_loop(storage.load_eval_run, fixture.campaign.run_ids[0], TOYHOST_SCOPE)
    assert run is not None
    off_loop(
        storage.save_eval_run, run.model_copy(update={"status": "running", "completed_at": None, "completeness": None})
    )

    lost = await job_poll(fixture.host, run_job_id(run.id), TOYHOST_SCOPE)
    assert (lost.state, lost.status, lost.done) == ("lost", "cancelled", True)
    assert lost.detail is not None and "carries no lease" in lost.detail
    assert "ended before" in lost.detail, "the lost cause names why nothing is renewing it"
    stored = off_loop(_run, fixture.host, run.id)
    assert stored.completeness is not None and stored.completeness.counted_from == "stored_results"
    assert stored.cancellation_reason == f"lost: {lost.detail}"

    with pytest.raises(ValidationFailedError, match="it was lost: it carries no lease"):
        await job_cancel(fixture.host, run_job_id(run.id), TOYHOST_SCOPE)


async def test_a_sweep_reading_running_with_no_lease_reads_lost() -> None:
    fixture = off_loop(ops_fixture)
    sweep = EvalSweep(
        scope_id=TOYHOST_SCOPE,
        campaign_id=fixture.campaign.id,
        template_id=toyhost_template().id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        arms=[SweepArmRecord(label="a", model=RUN_MODELS[0])],
        max_concurrent_arms=1,
    )
    off_loop(fixture.host.eval_host.storage.save_sweep, sweep)

    status = await job_poll(fixture.host, f"sweep:{sweep.id}", TOYHOST_SCOPE)
    assert (status.state, status.status) == ("lost", "cancelled")
    assert status.detail is not None and "no further arm will be launched" in status.detail


# =============================================================================
# Scope
# =============================================================================


async def test_another_scopes_job_reads_absent_and_its_cancel_is_refused() -> None:
    gate = asyncio.Event()
    fixture = off_loop(ops_fixture, gate=gate)
    (job,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    await asyncio.sleep(0)

    with pytest.raises(NotFoundError):
        await job_poll(fixture.host, job.job_id, "some-other-scope")
    with pytest.raises(NotFoundError):
        await job_cancel(fixture.host, job.job_id, "some-other-scope")

    assert (await job_poll(fixture.host, job.job_id, TOYHOST_SCOPE)).state == "running"
    assert off_loop(_attempt, fixture.host, job.job_id).cancel_requested_at is None, "the refused cancel asked nothing"
    gate.set()
    assert (await settled(fixture.host, job.job_id)).state == "completed"


# =============================================================================
# The reclaim
# =============================================================================


def test_the_reclaim_writes_lapsed_runs_lost_and_leaves_any_process_live_run_alone() -> None:
    fixture = ops_fixture(store=ClockedStore())
    storage = fixture.host.eval_host.storage
    stored = storage.load_eval_run(fixture.campaign.run_ids[0], TOYHOST_SCOPE)
    assert stored is not None
    live, lapsed, unleased = (
        stored.model_copy(update={"id": f"run-{name}"}) for name in ("live", "lapsed", "unleased")
    )
    running: dict[str, Any] = {"status": "running", "completed_at": None}
    storage.save_eval_run(
        live.model_copy(
            update={**running, "lease": JobLease(holder="another-process", expires_at="2026-10-10T12:01:00+00:00")}
        )
    )
    storage.save_eval_run(
        lapsed.model_copy(
            update={**running, "lease": JobLease(holder="another-process", expires_at="2026-10-10T11:59:00+00:00")}
        )
    )
    storage.save_eval_run(unleased.model_copy(update=running))

    report = sweep_abandoned_runs(storage, [TOYHOST_SCOPE])

    assert sorted(report.cancelled_run_ids) == sorted([lapsed.id, unleased.id])
    assert (report.scanned, report.skipped_live, report.already_settled, report.unreadable) == (3, 1, 0, 0)
    assert _run(fixture.host, live.id).status == "running"
    again = sweep_abandoned_runs(storage, [TOYHOST_SCOPE])
    assert (again.cancelled_run_ids, again.skipped_live) == ([], 1), "a second reclaim writes nothing twice"
    assert settle_job_record(storage, RUN_JOB, lapsed.id, TOYHOST_SCOPE)[1] is False


# =============================================================================
# Sweeps
# =============================================================================


def _sweeping_host(store: InMemoryDocumentStore, *, job_lease_s: float = 60.0) -> OpsHost:
    """A toy host whose extractions each take a moment, so a sweep's arms are seen running."""
    storage = EvalStorage(store)
    storage.save_template(toyhost_template())
    client = ScriptedExtractionClient(
        tuple(type(script)(**{**vars(script), "latency_s": 0.05}) for script in TOY_SCRIPTS)
    )
    launch, _client = toyhost_launch_host(storage=storage, client=client, job_lease_s=job_lease_s)
    return OpsHost(launch=launch)


def _three_arm_sweep() -> SweepArguments:
    # Arm after arm: what these read is the fence checked before each further arm is launched.
    return style_sweep(STYLES, arm_schedule="sequential")


async def _first_arm_running(host: OpsHost, job_id: str) -> None:
    async with asyncio.timeout(10):
        while (await job_poll(host, job_id, TOYHOST_SCOPE)).progress.get("arms", {}).get(STYLES[0]) != "running":
            await asyncio.sleep(0.005)


def test_a_job_asks_whether_it_still_holds_its_record_before_it_spends_again() -> None:
    """``require_held``: a live record passes, a lapsed one is written lost and refused, an ended one is refused."""
    fixture = ops_fixture(store=ClockedStore())
    storage = fixture.host.eval_host.storage
    sweep = EvalSweep(
        scope_id=TOYHOST_SCOPE,
        campaign_id=fixture.campaign.id,
        template_id=toyhost_template().id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        arms=[SweepArmRecord(label="a", model=RUN_MODELS[0])],
        max_concurrent_arms=1,
        lease=JobLease(holder="this-process", expires_at=(T0 + timedelta(seconds=1)).isoformat()),
    )
    storage.save_sweep(sweep)

    require_held(storage, SWEEP_JOB, sweep.id, TOYHOST_SCOPE)  # live: nothing raised, nothing written
    assert storage.load_job_record(EvalSweep, sweep.id, TOYHOST_SCOPE)[0] == sweep

    storage.save_sweep(sweep.model_copy(update={"lease": JobLease(holder="x", expires_at=T0.isoformat())}))
    with pytest.raises(JobFenced, match="was lost; it starts nothing more"):
        require_held(storage, SWEEP_JOB, sweep.id, TOYHOST_SCOPE)
    lost, _ = storage.load_job_record(EvalSweep, sweep.id, TOYHOST_SCOPE)
    assert lost is not None and lost.lost is not None, "the lapse was written, as any reader writes it"
    with pytest.raises(JobFenced):
        require_held(storage, SWEEP_JOB, sweep.id, TOYHOST_SCOPE)
    require_held(storage, SWEEP_JOB, "never-stored", TOYHOST_SCOPE)


async def test_a_sweep_another_process_runs_is_cancelled_from_there(monkeypatch: pytest.MonkeyPatch) -> None:
    # The first arm runs until the cancel stops it, so the cancel lands before any further arm whatever the lease;
    # and the lease is not 0.3 s: a loaded machine left a renewal's store call unreturned that long, and the holder
    # rightly fenced the sweep as lost before the cancel reached it. The holder acts on the cancel at its next
    # renewal, a third of the lease.
    held_extraction(monkeypatch)
    holder = off_loop(_sweeping_host, InMemoryDocumentStore(), job_lease_s=3.0)
    elsewhere = other_process(holder)
    (job,) = (await sweep_launch(holder, _three_arm_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    await _first_arm_running(elsewhere, job.job_id)

    # The first cancel lets the arm's cells in flight finish: held, they keep it running. The second, a later request
    # on the record, cuts them. Each is heard at the holder's next renewal, a third of the lease.
    await job_cancel(elsewhere, job.job_id, TOYHOST_SCOPE)
    await asyncio.sleep(2.0)
    await job_cancel(elsewhere, job.job_id, TOYHOST_SCOPE)
    ended = await settled(elsewhere, job.job_id)

    assert ended.state == "cancelled"
    arms = ended.progress["arms"]
    assert arms[STYLES[2]] == "not_launched", "the holder stopped the sweep before its last arm"
    assert set(arms.values()) <= {"completed", "cancelled", "not_launched"}
    assert arms == {STYLES[0]: "cancelled", STYLES[1]: "not_launched", STYLES[2]: "not_launched"}, (
        "the cancel stopped the arm it found running and launched no other"
    )


async def test_a_sweep_whose_lease_lapsed_reads_lost_and_launches_nothing_more() -> None:
    store = ClockedStore()
    holder = off_loop(_sweeping_host, store)
    elsewhere = other_process(holder)
    (job,) = (await sweep_launch(holder, _three_arm_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    sweep_id = job.job_id.removeprefix("sweep:")
    await _first_arm_running(elsewhere, job.job_id)

    store.at = T0 + timedelta(seconds=61)
    lost = await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)
    assert (lost.state, lost.status) == ("lost", "cancelled")

    await until(lambda: not holder.launch.job_manager.is_task_active(sweep_id))
    after = await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)
    assert after.state == "lost"
    # Counted in the store, not off the sweep's record: the fence makes that record unwritable, so an arm launched
    # after the loss is exactly the one it could never name.
    runs = off_loop(holder.eval_host.storage.query_eval_runs, TOYHOST_SCOPE)
    assert len(runs) == 1, f"the fenced sweep launched no further arm; the store holds {len(runs)} run(s)"
    assert runs[0].overlays.get("prompt_style") == STYLES[0]
    sweep, _ = off_loop(holder.eval_host.storage.load_job_record, EvalSweep, sweep_id, TOYHOST_SCOPE)
    assert sweep is not None and sweep.outcome == "cancelled" and sweep.lost is not None


def _interleaved_sweep() -> SweepArguments:
    return _three_arm_sweep().model_copy(update={"arm_schedule": None})


async def _every_arm_running(host: OpsHost, job_id: str) -> None:
    async with asyncio.timeout(10):
        while set((await job_poll(host, job_id, TOYHOST_SCOPE)).progress.get("arms", {}).values()) != {"running"}:
            await asyncio.sleep(0.005)


async def test_an_interleaved_sweep_cancelled_part_way_stops_every_arm_it_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held_extraction(monkeypatch)  # every arm's cells wait until the cancel stops them
    holder = off_loop(_sweeping_host, InMemoryDocumentStore())
    (job,) = (await sweep_launch(holder, _interleaved_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    await _every_arm_running(holder, job.job_id)

    # The first cancel lets the cells in flight finish: held, they keep the arms running. The second cuts them.
    await job_cancel(holder, job.job_id, TOYHOST_SCOPE)
    await asyncio.sleep(0.05)
    await job_cancel(holder, job.job_id, TOYHOST_SCOPE)
    ended = await settled(holder, job.job_id)

    assert ended.state == "cancelled"
    assert set(ended.progress["arms"].values()) == {"cancelled"}, "one cancel stopped every arm of the one launch"
    sweep, _ = off_loop(
        holder.eval_host.storage.load_job_record, EvalSweep, job.job_id.removeprefix("sweep:"), TOYHOST_SCOPE
    )
    assert sweep is not None and sweep.arm_schedule == "interleaved"
    campaign = off_loop(holder.eval_host.storage.load_campaign, sweep.campaign_id, TOYHOST_SCOPE)
    assert campaign is not None and len(campaign.run_ids) == 3, "every arm it started stays a member"


async def test_an_interleaved_sweep_whose_record_reads_lost_while_its_arms_prepare_starts_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ClockedStore()
    holder = off_loop(_sweeping_host, store)
    prepared: list[str] = []

    async def prepare_then_lapse(*args: Any, **kwargs: Any) -> Any:
        runs = await start_run(*args, **kwargs)
        prepared.extend(run.id for run in runs)
        if len(prepared) == 3:
            # The last arm is prepared, and the sweep's lease lapses before any arm starts: a long preparation.
            store.at = T0 + timedelta(seconds=61)
        return runs

    monkeypatch.setattr(sweeps, "start_run", prepare_then_lapse)
    (job,) = (await sweep_launch(holder, _interleaved_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    sweep_id = job.job_id.removeprefix("sweep:")
    await until(lambda: not holder.launch.job_manager.is_task_active(sweep_id))

    assert len(prepared) == 3, "every arm was prepared"
    assert off_loop(holder.eval_host.storage.query_eval_runs, TOYHOST_SCOPE) == [], (
        "the sweep found its record lost before starting them, so it started none it could no longer name"
    )
    sweep, _ = off_loop(holder.eval_host.storage.load_job_record, EvalSweep, sweep_id, TOYHOST_SCOPE)
    assert sweep is not None and sweep.lost is not None and all(arm.run_id is None for arm in sweep.arms)


async def test_an_interleaved_sweep_whose_lease_lapsed_while_its_arms_ran_reads_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held_extraction(monkeypatch)  # its arms run on until the holder lets go
    store = ClockedStore()
    # A short lease, so the holder's own renewal finds the loss: its arms are all launched, and it awaits them.
    holder = off_loop(_sweeping_host, store, job_lease_s=0.9)
    elsewhere = other_process(holder)
    (job,) = (await sweep_launch(holder, _interleaved_sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    sweep_id = job.job_id.removeprefix("sweep:")
    await _every_arm_running(elsewhere, job.job_id)

    store.at = T0 + timedelta(seconds=61)
    lost = await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)
    assert (lost.state, lost.status) == ("lost", "cancelled")

    await until(lambda: not holder.launch.job_manager.is_task_active(sweep_id))
    sweep, _ = off_loop(holder.eval_host.storage.load_job_record, EvalSweep, sweep_id, TOYHOST_SCOPE)
    assert sweep is not None and sweep.outcome == "cancelled" and sweep.lost is not None, (
        "the holder wrote no ending over the loss"
    )
    assert len(off_loop(holder.eval_host.storage.query_eval_runs, TOYHOST_SCOPE)) == 3


# =============================================================================
# One generation of a campaign at a time, across processes
# =============================================================================


class RacingStore(InMemoryDocumentStore):
    """Holds the two claims of a campaign's generation slot until both have read it, so both race the write.

    Each start reads the slot twice: once before it prepares (a cheap early refusal) and once in its claim. The
    third and fourth reads are the two claims; each waits for the other, so both find the slot empty and both
    try to create it.
    """

    def __init__(self) -> None:
        """Arm the barrier the two claims meet at."""
        super().__init__()
        self.slot_reads = 0
        self._claims = threading.Barrier(2, timeout=5)

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        """Read, holding a claim's read of the slot until the other claim has read it too."""
        found = super().get_with_etag(doc_id, scope_id)
        if doc_id.startswith("generation-slot:"):
            self.slot_reads += 1
            if self.slot_reads in (3, 4):
                self._claims.wait()
        return found


async def test_two_processes_racing_a_generation_start_one_wins_and_the_other_is_refused_naming_it() -> None:
    gate = asyncio.Event()
    store = RacingStore()
    first = off_loop(ops_fixture, gate=gate, store=store)
    second = other_process(first.host)

    outcomes = await asyncio.gather(
        generate(first.host, first.campaign.id, TOYHOST_SCOPE),
        generate(second, first.campaign.id, TOYHOST_SCOPE),
        return_exceptions=True,
    )

    started = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(started) == 1 and len(refused) == 1, outcomes
    assert store.slot_reads >= 4, "both starts reached the claim"
    (job,) = started[0].jobs
    assert isinstance(refused[0], ConflictError)
    assert f"(job {job.job_id})" in str(refused[0]), "the refusal names the live attempt"

    attempts = {
        attempt.id: attempt
        for attempt in off_loop(
            first.host.eval_host.storage.list_analysis_attempts_by_campaign, first.campaign.id, TOYHOST_SCOPE
        )
    }
    loser = next(attempt for attempt_id, attempt in attempts.items() if attempt_id != job.job_id.rsplit(":", 1)[1])
    assert loser.outcome == "failed" and loser.calls == 0
    assert loser.error is not None and loser.error.startswith("refused before any call") and job.job_id in loser.error

    gate.set()
    assert (await settled(first.host, job.job_id)).state == "completed"


async def test_a_generation_slot_is_taken_over_once_its_attempt_has_ended_or_lapsed() -> None:
    gate = asyncio.Event()
    store = ClockedStore()
    holder = off_loop(ops_fixture, gate=gate, store=store)
    elsewhere = other_process(holder.host)
    (job,) = (await generate(holder.host, holder.campaign.id, TOYHOST_SCOPE)).jobs

    with pytest.raises(ConflictError, match=f"job {job.job_id}"):
        await generate(elsewhere, holder.campaign.id, TOYHOST_SCOPE)

    store.at = T0 + timedelta(seconds=61)  # the holder's process went away
    (taken,) = (await generate(elsewhere, holder.campaign.id, TOYHOST_SCOPE)).jobs
    assert taken.job_id != job.job_id
    assert (await job_poll(elsewhere, job.job_id, TOYHOST_SCOPE)).state == "lost"
    slot, _ = off_loop(elsewhere.eval_host.storage.load_generation_slot_with_etag, holder.campaign.id, TOYHOST_SCOPE)
    assert slot is not None and slot.attempt_id == taken.job_id.rsplit(":", 1)[1]
    gate.set()


# =============================================================================
# A holder's own writes keep its lease
# =============================================================================


class RunRenewalLosingStore(InMemoryDocumentStore):
    """Every renewal of a run loses its race to the run's own writes, as a run ticking fast over a slow store sees.

    A conditional write of a run that changes nothing but its lease (a renewal) is refused as a lost race; every other
    write lands, the run's own progress and status writes included.
    """

    def __init__(self) -> None:
        """Count the refused renewal attempts."""
        super().__init__()
        self.renewal_attempts_refused = 0

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a run's write moving only its lease; write anything else."""
        if if_match is not None and document.get("doc_type") == "eval_run":
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and {**stored, "lease": None} == {**document, "lease": None}:
                self.renewal_attempts_refused += 1
                raise StoreConflict("the run's own write reached the record first")
        super().upsert(document, if_match=if_match, create_only=create_only)


def _paced_extraction(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Make every extraction take ``seconds``, so a run's cells, and its progress writes, come at that pace."""
    extract = ScriptedExtractionClient.extract

    async def paced(self: ScriptedExtractionClient, request: Any) -> Any:
        await asyncio.sleep(seconds)
        return await extract(self, request)

    monkeypatch.setattr(ScriptedExtractionClient, "extract", paced)


async def test_a_run_whose_renewals_lose_to_its_own_writes_for_two_leases_keeps_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paced_extraction(monkeypatch, 0.6)  # thirty cells, four at a time: progress writes in bursts for about 5 s
    store = RunRenewalLosingStore()
    host = off_loop(ops_fixture, store=store, job_lease_s=1.8)
    run_id = await launched_run(host.host, k_runs=10)

    ended = await settled(host.host, run_job_id(run_id))

    run = off_loop(_run, host.host, run_id)
    assert (ended.state, run.status, run.lost, run.faults) == ("completed", "completed", None, []), run.faults
    assert run.completed_at is not None
    lasted = (datetime.fromisoformat(run.completed_at) - datetime.fromisoformat(run.created_at)).total_seconds()
    assert lasted >= 2 * 1.8, f"the run lasted {lasted:.1f}s, not two leases: its lease was never at risk"
    assert store.renewal_attempts_refused >= 6, "the run's renewals lost their races to its own writes throughout"


async def test_a_run_whose_renewals_lose_to_its_own_writes_still_hears_a_cancel_from_another_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paced_extraction(monkeypatch, 0.6)
    store = RunRenewalLosingStore()
    holder = off_loop(ops_fixture, store=store, job_lease_s=3.0)  # renewed every second
    run_id = await launched_run(holder.host, k_runs=10)

    asked = time.monotonic()
    await job_cancel(other_process(holder.host), run_job_id(run_id), TOYHOST_SCOPE, reason="stop it from over here")
    ended = await settled(holder.host, run_job_id(run_id))

    assert (ended.state, ended.status) == ("cancelled", "cancelled"), "the cancel reached a run no renewal reached"
    assert time.monotonic() - asked < 2.0, "within two renewal intervals, from the run's own next write"
    assert ended.detail is not None and "stop it from over here" in ended.detail
    assert off_loop(_run, holder.host, run_id).lost is None


def _stored_run(storage: EvalStorage, run_id: str) -> tuple[EvalRun, str | None]:
    run, etag = storage.load_job_record(EvalRun, run_id, TOYHOST_SCOPE)
    assert run is not None
    return run, etag


async def _own_write(
    leases: JobLeases, storage: EvalStorage, run_id: str, *, tick: int = 1, status: str = "running"
) -> EvalRun:
    """The run's own write, made as the holder makes it: read, then written through the leases."""
    stored, etag = off_loop(_stored_run, storage, run_id)
    ticked = stored.model_copy(update={"progress": {"cells": tick}, "status": status})
    return await asyncio.to_thread(
        leases.write_own, stored, ticked, lambda written: storage.save_eval_run(written, if_match=etag)
    )


def _seeded_run(storage: EvalStorage, run_id: str, lease: JobLease) -> EvalRun:
    run = make_eval_run(id=run_id, scope_id=TOYHOST_SCOPE, status="running", lease=lease)
    off_loop(storage.save_job_record, run.to_dict(), if_match=None, create_only=True)
    return run


#: The lease the own-write tests hold, renewed every second: an own write extends it only once its last extension is
#: half an interval old, so each is made :data:`DUE_S` after the hold, before the first renewal at 1 s. The holder's
#: time is the test's (:class:`~packages.evals.tests.lease_support.DrivenClock`), so no renewal comes until a test
#: moves time to it: on wall time a stalled runner let the renewal at 1 s land first.
OWN_LEASE_S = 3.0

#: How long after a hold an own write is made so that it extends the lease, inside the first renewal interval.
DUE_S = 0.6

#: A lease the holder-level tests hold, renewed every half second: thirds and multiples exact in binary, so every
#: boundary a test names is an exact instant on the driven clock.
SHORT_LEASE_S = 1.5

#: One renewal interval of :data:`SHORT_LEASE_S`.
SHORT_EVERY_S = SHORT_LEASE_S / 3


def _driven(storage: EvalStorage, clock: DrivenClock, lease_s: float) -> JobLeases:
    """Leases over ``storage`` on the test's clock."""
    return JobLeases(storage, lease_s=lease_s, clock=clock, sleep=clock.sleep)


async def test_an_own_write_never_revives_a_lease_the_stores_clock_reads_lapsed() -> None:
    store = ClockedStore()
    clock = DrivenClock()  # the store's time is set by hand: it runs ahead of the holder's
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    stopped: list[str] = []
    try:
        seeded = _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x"))
        clock.advance_to(DUE_S)
        store.at = T0 + timedelta(seconds=4)  # past the expiry by the store's clock; no reader has looked

        with pytest.raises(JobFenced, match="lapsed"):
            await _own_write(leases, storage, "run-own")
        await asyncio.sleep(0.05)

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert after.lease == seeded.lease, "the lapsed lease was carried as it was, never extended"
        assert after.progress != {"cells": 1}, "the write itself was not made"
        assert after.lost is not None, "the lapse was written lost, as a renewal finding it writes it"
        assert leases.fenced("run-own") and stopped == ["x"], "the holder let it go and stopped its job"
    finally:
        await clock.run_out(leases.shut_down())


@pytest.mark.parametrize(
    ("whose", "extended"),
    [
        ("this process's, held here", True),
        ("another process's, not held here", False),
        ("this process's, not held here", False),
    ],
)
async def test_an_own_write_extends_only_a_lease_this_process_holds(whose: str, extended: bool) -> None:
    store = ClockedStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    try:
        lease = (
            JobLease(holder="another-process", expires_at=(T0 + timedelta(seconds=OWN_LEASE_S)).isoformat())
            if whose == "another process's, not held here"
            else off_loop(leases.grant)
        )
        _seeded_run(storage, "run-own", lease)
        if whose == "this process's, held here":
            leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        clock.advance_to(DUE_S)
        store.at = T0 + timedelta(seconds=1)

        written = await _own_write(leases, storage, "run-own")

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert after.progress == {"cells": 1} and after.lease == written.lease, "the write landed"
        expected = (
            JobLease(holder=leases.holder_id, expires_at=(T0 + timedelta(seconds=1 + OWN_LEASE_S)).isoformat())
            if extended
            else lease
        )
        assert after.lease == expected, f"{whose}: extended {extended}"
    finally:
        await clock.run_out(leases.shut_down())


class ClockFailingStore(ClockedStore):
    """A clocked store whose clock, once told to, cannot be read: the store is reachable, its time is not."""

    def __init__(self) -> None:
        """Start with a readable clock."""
        super().__init__()
        self.clock_down = False
        self.clock_reads = 0

    def now(self) -> datetime:
        """The store's time, or a failure while the clock is down."""
        self.clock_reads += 1
        if self.clock_down:
            raise RuntimeError("the store's clock query failed")
        return self.at


@pytest.mark.parametrize(
    "passed_to",
    ["another process", "this process at a later epoch"],
)
async def test_an_own_write_of_a_record_whose_lease_passed_to_another_holding_is_fenced(passed_to: str) -> None:
    """A run held here whose stored lease now names another holding: its progress write is refused, and it stops."""
    store = ClockedStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    stopped: list[str] = []
    try:
        granted = off_loop(leases.grant)
        _seeded_run(storage, "run-own", granted)
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x"))
        later = (
            JobLease(holder="another-process", expires_at=granted.expires_at, epoch=1)
            if passed_to == "another process"
            else granted.model_copy(update={"epoch": 1})
        )
        stored, etag = off_loop(_stored_run, storage, "run-own")
        off_loop(storage.save_eval_run, stored.model_copy(update={"lease": later}), if_match=etag)

        with pytest.raises(JobFenced, match="passed to process"):
            await _own_write(leases, storage, "run-own")
        await asyncio.sleep(0.05)

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert (after.lease, after.progress) == (later, stored.progress), "nothing was written"
        assert leases.fenced("run-own") and stopped == ["x"], "the holder let it go and stopped its job"
    finally:
        await clock.run_out(leases.shut_down())


async def test_a_renewal_finding_its_lease_at_a_later_epoch_stops_the_job() -> None:
    """The same process holding the record's lease at another epoch is another holding: the renewal fences it."""
    store = ClockedStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    stopped: list[str] = []
    try:
        granted = off_loop(leases.grant)
        _seeded_run(storage, "run-own", granted)
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x"))
        stored, etag = off_loop(_stored_run, storage, "run-own")
        later = granted.model_copy(update={"epoch": 1})
        off_loop(storage.save_eval_run, stored.model_copy(update={"lease": later}), if_match=etag)
        await clock.waits()

        clock.advance_to(1.0 - 2**-10)  # just short of the first renewal: nothing has read the record yet
        assert stopped == [] and not leases.fenced("run-own")
        clock.advance_to(1.0)  # the first renewal, at one interval
        await until(lambda: stopped == ["x"])

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert after.lease == later, "the renewal did not extend a lease it no longer holds"
        assert leases.fenced("run-own")
    finally:
        await clock.run_out(leases.shut_down())


async def test_an_own_write_whose_clock_read_fails_still_lands_with_its_lease_as_stored(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = ClockFailingStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    try:
        seeded = _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        clock.advance_to(DUE_S)
        store.at, store.clock_down = T0 + timedelta(seconds=1), True

        await _own_write(leases, storage, "run-own")

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert after.progress == {"cells": 1} and after.lease == seeded.lease, "it landed, carrying the lease as stored"
        assert any("could not be read to extend the lease" in record.getMessage() for record in caplog.records)
    finally:
        store.clock_down = False
        await clock.run_out(leases.shut_down())


async def test_an_own_write_soon_after_the_lease_was_extended_reads_no_clock_and_carries_it() -> None:
    store = ClockFailingStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    try:
        seeded = _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        reads = store.clock_reads
        clock.advance_to(OWN_LEASE_S / 3 / 2 - 2**-10)  # just under half an interval after the hold extended it

        await _own_write(leases, storage, "run-own")

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert after.progress == {"cells": 1} and after.lease == seeded.lease, "it landed, its lease as stored"
        assert store.clock_reads == reads, "no renewal was due, so the store's clock was not read"
    finally:
        await clock.run_out(leases.shut_down())


async def test_a_write_that_ends_the_job_does_not_extend_its_lease_or_deliver_a_cancel() -> None:
    store = ClockedStore()
    clock = DrivenClock()
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    cancelled: list[str | None] = []
    try:
        seeded = _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=cancelled.append, stop=lambda: None)
        off_loop(request_job_cancel, storage, "run-own", TOYHOST_SCOPE, reason="too late")
        clock.advance_to(DUE_S)
        store.at = T0 + timedelta(seconds=1)

        await _own_write(leases, storage, "run-own", status="completed")
        await asyncio.sleep(0.05)

        after, _ = off_loop(_stored_run, storage, "run-own")
        assert (after.status, after.lease) == ("completed", seeded.lease), "its ending carried the lease as stored"
        assert cancelled == [], "a cancel does not reach a job its own write just ended"
    finally:
        await clock.run_out(leases.shut_down())


async def test_a_cancel_reaches_the_job_once_though_an_own_write_and_a_renewal_both_find_it() -> None:
    store = ClockedStore()
    clock = DrivenClock(store)  # the store's time moves with the holder's, so each extension says when it was made
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    cancelled: list[str | None] = []

    def expires_at(at: float) -> bool:
        """Whether the stored lease was last extended at ``at`` s."""
        lease = off_loop(_stored_run, storage, "run-own")[0].lease
        return lease is not None and lease.expires() == T0 + timedelta(seconds=at + OWN_LEASE_S)

    try:
        _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-own", TOYHOST_SCOPE, cancel=cancelled.append, stop=lambda: None)
        off_loop(request_job_cancel, storage, "run-own", TOYHOST_SCOPE, reason="stop it")
        await clock.waits()
        clock.advance_to(DUE_S)

        await _own_write(leases, storage, "run-own", tick=1)  # finds the cancel and delivers it
        await until(lambda: cancelled == ["stop it"])
        clock.advance_to(1.0)  # the first renewal, at one interval, finds it too
        await until(lambda: expires_at(1.0))
        clock.advance_to(1.0 + DUE_S)
        await _own_write(leases, storage, "run-own", tick=2)  # and so does the next own write that extends it
        assert expires_at(1.0 + DUE_S), "the write extended the lease, so it read the cancel again"
        clock.advance_to(2.0)  # the second renewal
        await until(lambda: expires_at(2.0))
        clock.advance_to(2.0 + DUE_S)
        await _own_write(leases, storage, "run-own", tick=3)
        await asyncio.sleep(0.05)

        assert cancelled == ["stop it"], "handed to the job once"
    finally:
        await clock.run_out(leases.shut_down())


class RenewalHangingStore(ClockedStore):
    """A store where a hanging run's renewal (a conditional write moving only its lease) hangs until released, and
    everything else lands: a renewal-path hang, a dead connection only the lease pool's threads hold.

    Every run hangs by default; ``hanging`` names the runs that do when it is set.
    """

    def __init__(self, hanging: set[str] | None = None) -> None:
        """Hang the renewals of ``hanging`` (every run's when None) until released; count each run's renewals sent."""
        super().__init__()
        self.hanging = hanging
        self.release = threading.Event()
        self.renewals_sent: dict[str, int] = {}

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Hang a write moving only a hanging run's lease; write anything else."""
        run_id = str(document["id"])
        if if_match is not None and document.get("doc_type") == "eval_run":
            stored = self.get(run_id, str(document["scope_id"]))
            if stored is not None and {**stored, "lease": None} == {**document, "lease": None}:
                self.renewals_sent[run_id] = self.renewals_sent.get(run_id, 0) + 1
                if self.hanging is None or run_id in self.hanging:
                    self.release.wait()
        super().upsert(document, if_match=if_match, create_only=create_only)


class RenewalLandingStore(RenewalHangingStore):
    """A :class:`RenewalHangingStore` that also says when a write made after the release has landed: the held
    renewal's, the only write in flight then."""

    def __init__(self) -> None:
        """Hang every run's renewal until released; nothing landed after the release yet."""
        super().__init__()
        self.landed = threading.Event()

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Write as the hanging store does, then say so once the release was given."""
        super().upsert(document, if_match=if_match, create_only=create_only)
        if self.release.is_set():
            self.landed.set()


async def test_two_cancels_reach_the_job_as_two_though_an_own_write_finds_the_second_while_a_renewal_waits() -> None:
    """Flips if the cancel request a renewal found is handed over under a later request an own write found while the
    renewal's verdict waited for the loop, or not handed over at all: the job then hears one cancel, not two, and a
    run drains when it should be cut. Each is handed over once, with its own reason and its own request."""
    store = RenewalLandingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, OWN_LEASE_S)
    heard: list[tuple[str | None, str | None]] = []
    try:
        _seeded_run(storage, "run-own", off_loop(leases.grant))
        leases.hold(
            RUN_JOB,
            "run-own",
            TOYHOST_SCOPE,
            cancel=lambda reason: heard.append((reason, leases.delivered("run-own"))),
            stop=lambda: None,
        )
        first = off_loop(request_job_cancel, storage, "run-own", TOYHOST_SCOPE, reason="first")
        await clock.waits()
        clock.advance_to(1.0)  # the first renewal reads the first request; its write waits on the store's gate
        await until(lambda: store.renewals_sent.get("run-own") == 1)

        def second_found_while_the_renewal_waits_for_the_loop() -> str | None:
            """On a worker while the loop is held: the renewal lands and returns, then a second request is written
            and the job's own write finds it, all before the loop reads the renewal's verdict."""
            store.release.set()
            assert store.landed.wait(5), "the renewal's write landed"
            time.sleep(0.05)  # the renewal's worker returns its verdict as soon as its write has landed
            second = request_job_cancel(storage, "run-own", TOYHOST_SCOPE, reason="second")
            stored, etag = _stored_run(storage, "run-own")
            ticked = stored.model_copy(update={"progress": {"cells": 1}})
            leases.write_own(stored, ticked, lambda written: storage.save_eval_run(written, if_match=etag))
            return second

        second = off_loop(second_found_while_the_renewal_waits_for_the_loop)
        await until(lambda: len(heard) == 2)

        assert first is not None and second is not None and first != second
        assert sorted(heard) == [("first", first), ("second", second)], "two requests, each handed over once"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


def _live_lease(storage: EvalStorage, run_id: str, at: datetime) -> bool:
    """Whether the stored run's lease is unexpired at the store's time ``at``."""
    lease = off_loop(_stored_run, storage, run_id)[0].lease
    return lease is not None and lease.expires() > at


def _extended_at(storage: EvalStorage, run_id: str, at: float, lease_s: float = SHORT_LEASE_S) -> bool:
    """Whether the stored run's lease was last extended at ``at`` s on the driven clock: to exactly a lease past it."""
    lease = off_loop(_stored_run, storage, run_id)[0].lease
    return lease is not None and lease.expires() == T0 + timedelta(seconds=at + lease_s)


async def test_a_stuck_renewal_is_never_resent_its_own_writes_keep_the_lease_and_renewal_resumes_once_it_returns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = RenewalHangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)  # renewed every 0.5 s; the first renewal, at 0.5 s, hangs
    stopped: list[str] = []
    try:
        _seeded_run(storage, "run-hung", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-hung", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x"))
        await clock.waits()

        # the job writes every 3/8 s (past half an interval: each write extends the lease) for three whole leases:
        # its renewal is stuck from 0.5 s, found hung at 1.8 s, and due again every interval since
        tick = 0
        while clock.now < 3 * SHORT_LEASE_S:
            tick += 1
            await _own_write(leases, storage, "run-hung", tick=tick)
            assert _extended_at(storage, "run-hung", clock.now), "the job's own write extended the lease"
            clock.advance_to(clock.now + 0.375)
        await until(
            lambda: any("renewal stuck — kept by the job's own writes" in r.getMessage() for r in caplog.records)
        )

        assert stopped == [] and leases.holds("run-hung") and not leases.fenced("run-hung"), (
            "its own writes kept the lease the whole time its renewal was stuck, three leases"
        )
        assert store.renewals_sent == {"run-hung": 1}, "no second renewal was sent while the first was stuck"

        # the stuck call returns; the job stops writing, so only renewals can keep its lease. The pool it hung in was
        # retired, so its thread ends once the call is done: then no renewal waits on it.
        stuck_pool = _lease_threads()
        store.release.set()
        await until(lambda: not (_lease_threads() & stuck_pool))
        last_write = clock.now - 0.375
        for interval in range(10, 14):  # each interval to past a whole lease since its last own write
            clock.advance_to(interval * SHORT_EVERY_S)
            await until(lambda at=interval * SHORT_EVERY_S: _extended_at(storage, "run-hung", at))

        assert clock.now - last_write > SHORT_LEASE_S, "the lease would have lapsed with no renewal"
        assert store.renewals_sent["run-hung"] >= 2, "renewal resumed once the stuck call returned"
        assert stopped == [] and not leases.fenced("run-hung") and _live_lease(storage, "run-hung", store.at), (
            "the resumed renewals keep the lease"
        )
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


async def test_hangs_retire_the_lease_pool_so_they_never_take_renewal_capacity_from_other_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job_leases, "LEASE_POOL_WORKERS", 2)  # two hangs in one pool would leave it no thread
    store = RenewalHangingStore(hanging={"run-a1", "run-a2", "run-a3"})
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)
    stopped: list[str] = []
    try:
        _seeded_run(storage, "run-b", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-b", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("b"))
        await clock.waits()
        for hanging in ("run-a1", "run-a2", "run-a3"):  # one after another, each hanging its first renewal
            _seeded_run(storage, hanging, off_loop(leases.grant))
            leases.hold(RUN_JOB, hanging, TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
            # its first renewal hangs at the next interval; a whole lease after its hold, it is found hung and
            # expired, nothing else keeping it; the healthy record is renewed at every interval meanwhile
            held_at = clock.now
            while clock.now < held_at + SHORT_LEASE_S:
                clock.advance_to(clock.now + SHORT_EVERY_S)
                await until(lambda: _extended_at(storage, "run-b", clock.now))
            assert leases.fenced(hanging), "stuck, found hung, and expired at its lease"

        assert all(store.renewals_sent[hanging] == 1 for hanging in ("run-a1", "run-a2", "run-a3"))
        assert stopped == [] and not leases.fenced("run-b") and _live_lease(storage, "run-b", store.at), (
            "the healthy record renewed on a fresh pool after every hang"
        )
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


class FaultHoldingStore(ClockedStore):
    """A store that refuses every renewal (a conditional write moving only a run's lease), and holds a write of a run's
    faults until released: an expiry is under way, writing why its record stopped, for as long as a test needs."""

    def __init__(self) -> None:
        """Refuse renewals, counting them; hold fault writes until :attr:`release` is set, noting in :attr:`fault_held`
        that one is."""
        super().__init__()
        self.refused = 0
        self.fault_held = threading.Event()
        self.release = threading.Event()

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Refuse a renewal, hold a fault write, and write anything else."""
        if if_match is not None and document.get("doc_type") == "eval_run":
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and {**stored, "lease": None} == {**document, "lease": None}:
                self.refused += 1
                raise RuntimeError("the store refuses renewals")
            if stored is not None and stored.get("faults") != document.get("faults"):
                self.fault_held.set()
                self.release.wait(timeout=10.0)
        super().upsert(document, if_match=if_match, create_only=create_only)


async def _expiry_under_way(store: FaultHoldingStore, clock: DrivenClock) -> None:
    """Move time a whole lease on, every renewal refused, until the expiry has let its record go and is writing why."""
    await clock.waits()
    for interval in (1, 2):
        clock.advance_to(interval * SHORT_EVERY_S)
        await until(lambda interval=interval: store.refused == interval)
    clock.advance_to(SHORT_LEASE_S)  # a whole lease since the hold: none left to send a renewal in; expired
    await until(store.fault_held.is_set)


async def test_a_shutdown_lets_an_expiry_already_running_write_why_and_stop_its_job() -> None:
    """A shutdown cancels the renewer, which cancelled every renewal it had started, an expiry partway through
    included: the record, already let go, was skipped by the shutdown's pass, its fault never written and its job
    never stopped, so it read lost by lapse with no cause. The expiry now runs on, and the shutdown waits for it."""
    store = FaultHoldingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)  # every renewal fails, so it expires at 1.5 s
    stopped: list[str] = []
    try:
        _seeded_run(storage, "run-lapsing", off_loop(leases.grant))
        leases.hold(
            RUN_JOB, "run-lapsing", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x")
        )
        await _expiry_under_way(store, clock)  # the expiry let it go and is writing why
        assert leases.fenced("run-lapsing") and stopped == []

        shutting = asyncio.ensure_future(leases.shut_down())
        # under way: the renewer cancelled, it waits for the expiry, to its bound of two leases and an interval
        await until(lambda: clock.waiting() == [2 * SHORT_LEASE_S, SHORT_LEASE_S + 2 * SHORT_LEASE_S + SHORT_EVERY_S])
        began = clock.now
        assert not shutting.done(), "the shutdown waits for the expiry"
        store.release.set()  # the fault write lands once the shutdown is under way
        assert await shutting == [], "a record an expiry was stopping is not the shutdown's to write lost"

        assert clock.now == began, "it returned as the expiry ended, not at its own bound"
        assert stopped == ["x"], "the expiry ran on and stopped its job"
        run, _ = off_loop(_stored_run, storage, "run-lapsing")
        (fault,) = run.faults
        assert "could not renew it for 1.5s, its whole lease" in fault and "the store refuses renewals" in fault
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


class HangingStore(ClockedStore):
    """A store whose writes of the records named in :attr:`hanging` hang until :attr:`release` is set — a degraded
    store a process meets at SIGTERM — noting in :attr:`fault_hung` that a write of a record's faults is hanging."""

    def __init__(self) -> None:
        """Hang nothing yet."""
        super().__init__()
        self.hanging: set[str] = set()
        self.fault_hung = threading.Event()
        self.release = threading.Event()

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        """Hang a write of a record named in :attr:`hanging`; write anything else."""
        if str(document.get("id")) in self.hanging:
            stored = self.get(str(document["id"]), str(document["scope_id"]))
            if stored is not None and stored.get("faults") != document.get("faults"):
                self.fault_hung.set()
            self.release.wait(timeout=30.0)
        super().upsert(document, if_match=if_match, create_only=create_only)


async def _fault_write_hung(
    store: HangingStore, storage: EvalStorage, clock: DrivenClock, healthy: tuple[str, ...] = ()
) -> None:
    """Move time a whole lease on from 0 s, the hanging record's first renewal hung and ``healthy`` renewed at each
    interval, until the hanging record's expiry hangs writing why."""
    await clock.waits()
    clock.advance_to(SHORT_EVERY_S)  # the hanging record's renewal hangs, bounded by the 1 s left of its lease
    await until(lambda: SHORT_LEASE_S in clock.waiting())
    for record_id in healthy:
        await until(lambda record_id=record_id: _extended_at(storage, record_id, SHORT_EVERY_S))
    clock.advance_to(2 * SHORT_EVERY_S)
    await until(lambda: clock.waiting() == [SHORT_LEASE_S, SHORT_LEASE_S])  # the renewer waits beside the hung call
    for record_id in healthy:
        await until(lambda record_id=record_id: _extended_at(storage, record_id, 2 * SHORT_EVERY_S))
    clock.advance_to(SHORT_LEASE_S)  # the hung call's deadline: a whole lease unrenewed, so it is expired
    await until(store.fault_hung.is_set)


async def test_a_shutdown_over_a_store_whose_writes_hang_cancels_every_job_and_returns_within_its_timeout() -> None:
    """SIGTERM on a degraded store: a held job's loss write hangs, and another job's lease expiry hangs writing why.
    The shutdown waited on both — the loss with no bound, the expiry for two leases — before it cancelled a job, so
    live runs went on making model calls until the pod was killed. Now the jobs are cancelled once half the timeout
    has passed, the expiry is let run only until the timeout, and the shutdown returns within it."""
    store = HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)
    manager = EvalJobManager(storage, leases=leases)
    stopped: dict[str, float] = {}
    # The whole shutdown's bound: shorter than what is left of the hung expiry's own (a lease from 1.5 s), so the
    # shutdown, not the expiry, ends it. The leases' share runs on the driven clock; the job manager's own wait for
    # its cancelled jobs, after the leases', still reads wall time (EvalJobManager.shutdown), and they settle at once.
    timeout_s = 1.0

    def work(job_id: str) -> Any:
        async def forever() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped[job_id] = clock.now
                raise

        return forever

    try:
        for job_id in ("run-lapsing", "run-live"):
            _seeded_run(storage, job_id, off_loop(leases.grant))
            manager.start_task(job_id, work(job_id), budget_s=None, record=(RUN_JOB, TOYHOST_SCOPE))
        store.hanging.add("run-lapsing")  # its renewal hangs past its lease, so its expiry begins, and hangs too
        await _fault_write_hung(store, storage, clock, healthy=("run-live",))
        assert leases.fenced("run-lapsing") and not leases.fenced("run-live")
        store.hanging.add("run-live")  # and now the shutdown's write of the held job's loss hangs as well

        began = clock.now
        unsettled = await clock.run_out(manager.shutdown(timeout=timeout_s))

        assert clock.now - began == timeout_s, f"the leases waited exactly to the {timeout_s}s bound, never past it"
        assert stopped["run-live"] - began == timeout_s / 2, "the held job was cancelled at half the bound"
        assert unsettled == [] and set(stopped) == {"run-lapsing", "run-live"}, "every job was cancelled"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


def _lease_threads() -> set[threading.Thread]:
    """The lease pools' threads alive now."""
    return {thread for thread in threading.enumerate() if thread.name.startswith("eval-lease")}


async def test_an_expiry_cut_short_by_a_shutdown_makes_no_store_call_after_it() -> None:
    """An expiry still running when a shutdown's wait ended went on to its next write, which made a new lease pool
    after the shutdown had closed the last one — a pool, and a thread, nothing would ever close. It is cancelled at
    the shutdown's bound now, its job stopped, and no store call is made after the shutdown returns."""
    store = HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)
    stopped: list[str] = []
    try:
        _seeded_run(storage, "run-lapsing", off_loop(leases.grant))
        leases.hold(
            RUN_JOB, "run-lapsing", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: stopped.append("x")
        )
        store.hanging.add("run-lapsing")
        await _fault_write_hung(store, storage, clock)  # the expiry is writing why, and the store hangs

        shutting = asyncio.ensure_future(leases.shut_down(within=0.25))
        # under way: the shutdown's wait for the expiry ends at its bound, before the fault write's own at 3 s
        await until(lambda: clock.waiting() == [SHORT_LEASE_S + 0.25, 2 * SHORT_LEASE_S])
        assert not shutting.done() and stopped == [], "the shutdown waits for the expiry until its bound"
        clock.advance_to(clock.now + 0.25)  # the shutdown's bound
        await shutting
        after = _lease_threads()
        clock.advance_to(clock.now + SHORT_LEASE_S)  # past the lease that bounded the fault write: its next write due
        for _ in range(10):
            await asyncio.sleep(0)

        assert stopped == ["x"], "the cancelled expiry stopped its job"
        assert _lease_threads() <= after, "no lease thread was started after the shutdown returned"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


async def _a_shutdown_under_way(
    store: HangingStore, storage: EvalStorage, leases: JobLeases, clock: DrivenClock
) -> asyncio.Future[Any]:
    """A shutdown of ``leases`` that has taken the one lease it holds and hangs writing its loss: under way until the
    store is released or the test moves the driven clock past half its 1.5-second bound."""
    _seeded_run(storage, "run-held", off_loop(leases.grant))
    leases.hold(RUN_JOB, "run-held", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
    store.hanging.add("run-held")
    shutting = asyncio.ensure_future(leases.shut_down(within=1.5))
    await until(lambda: not leases.holds("run-held"))
    await until(lambda: clock.waiting() == [0.75])  # the bound on its loss write alone: the renewer is cancelled
    assert not shutting.done(), "the shutdown is still writing its loss"
    return shutting


async def test_a_lease_asked_for_during_a_shutdown_is_refused_naming_it_and_held_again_once_it_ends() -> None:
    """A hold during a shutdown reset the shutdown's state: its deadline was cleared (an expiry then wrote unbounded by
    it), its loss pass had already passed the new lease over, and the shutdown then marked the process down with that
    lease still held and renewing, its job never written lost. A hold is refused while a shutdown runs now, naming it,
    and the next one after it ends opens the leases again."""
    store = HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)
    try:
        shutting = await _a_shutdown_under_way(store, storage, leases, clock)
        _seeded_run(storage, "run-late", off_loop(leases.grant))

        with pytest.raises(ConflictError, match="shutting down") as refused:
            leases.hold(RUN_JOB, "run-late", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)

        assert f"({_SHUTDOWN})" in refused.value.message and "run-late" in refused.value.message
        assert not leases.holds("run-late"), "nothing was held"
        assert await clock.run_out(shutting) == [], "the hung loss is not among those written"
        assert not leases.holds("run-late"), "the shutdown ended holding nothing"

        store.release.set()
        _seeded_run(storage, "run-after", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-after", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        assert leases.holds("run-after"), "a hold once the shutdown ended opens the leases again"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


@pytest.mark.parametrize("ends", ["raises", "is cancelled", "is cancelled waiting for its renewer"])
async def test_a_shutdown_cut_short_leaves_the_leases_down_and_the_next_hold_opens_them(
    ends: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A shutdown that raised, or was cancelled, left the leases shutting down for the life of the process: every
    later hold was refused. It ends down however it ends, the cut logged, and the next hold opens the leases again."""
    store = HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)

    def broke() -> None:
        raise RuntimeError("the caller's cancel broke")

    try:
        with caplog.at_level(logging.ERROR, logger="threetears.evals.kernel.job_leases"):
            if ends == "raises":
                _seeded_run(storage, "run-held", off_loop(leases.grant))
                leases.hold(RUN_JOB, "run-held", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
                with pytest.raises(RuntimeError, match="cancel broke"):
                    await leases.shut_down(then=broke)
            elif ends == "is cancelled":
                shutting = await _a_shutdown_under_way(store, storage, leases, clock)
                shutting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await shutting
            else:
                # Cut short at its first await, the wait for its renewer: the lease it took is not held after it.
                _seeded_run(storage, "run-held", off_loop(leases.grant))
                leases.hold(RUN_JOB, "run-held", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
                shutting = asyncio.ensure_future(leases.shut_down())
                await asyncio.sleep(0)
                shutting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await shutting
        assert any("was cut short" in record.getMessage() for record in caplog.records)
        assert not leases.holds("run-held"), "no lease the shutdown took is held after it, for a renewer to renew"

        store.release.set()
        _seeded_run(storage, "run-after", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-after", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        assert leases.holds("run-after"), "a hold after the cut-short shutdown opens the leases again"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


async def test_a_task_or_a_launch_started_during_a_shutdown_is_refused_and_starts_nothing() -> None:
    """The job manager held a task's lease after it had made the task, so a hold refused would leave a task running
    with no lease; it holds first now, and a refused hold starts no task. A launch group refused while it saved its
    runs settles every one ``cancelled`` with the shutdown's cause, rather than leave them pending for a slot."""
    store = HangingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)
    manager = EvalJobManager(storage, leases=leases)
    began: list[str] = []

    async def work() -> None:
        began.append("ran")

    async def run_work(_progress: Any) -> None:
        began.append("ran")

    try:
        shutting = await _a_shutdown_under_way(store, storage, leases, clock)
        _seeded_run(storage, "task-late", off_loop(leases.grant))

        with pytest.raises(ConflictError, match="shutting down"):
            manager.start_task("task-late", work, budget_s=None, record=(RUN_JOB, TOYHOST_SCOPE))
        assert not manager.is_task_active("task-late") and not leases.holds("task-late")

        late = make_eval_run(id="run-group-late", scope_id=TOYHOST_SCOPE)
        with pytest.raises(ConflictError, match="shutting down"):
            await manager.start_group([(late, run_work, None)])
        settled_run, _ = off_loop(_stored_run, storage, "run-group-late")
        assert settled_run.status == "cancelled"
        assert settled_run.cancellation_reason is not None and "shutting down" in settled_run.cancellation_reason
        assert not leases.holds("run-group-late")

        await clock.run_out(shutting)
        await asyncio.sleep(0.05)
        assert began == [], "no refused work ran"
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


async def test_what_an_expiry_raises_after_its_renewal_was_cancelled_is_retrieved_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A shutdown cancels the renewal awaiting an expiry, so nothing awaited the expiry any more: what it raised
    went unretrieved. Its own done-callback retrieves it now, and logs it with the expiry it came from."""
    store = FaultHoldingStore()
    clock = DrivenClock(store)
    storage = EvalStorage(store)
    leases = _driven(storage, clock, SHORT_LEASE_S)

    def stop() -> None:
        raise RuntimeError("the job's stop broke")

    try:
        _seeded_run(storage, "run-lapsing", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-lapsing", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=stop)
        await _expiry_under_way(store, clock)
        with caplog.at_level(logging.ERROR, logger="threetears.evals.kernel.job_leases"):
            shutting = asyncio.ensure_future(leases.shut_down())
            # the shutdown is under way: it cancelled the renewer, and with it the renewal awaiting the expiry
            await until(
                lambda: clock.waiting() == [2 * SHORT_LEASE_S, SHORT_LEASE_S + 2 * SHORT_LEASE_S + SHORT_EVERY_S]
            )
            store.release.set()
            await shutting

        (line,) = [
            r
            for r in caplog.records
            if "eval.job_lease expiry eval-job-lease-expiry-run-lapsing raised" in r.getMessage()
        ]
        assert line.exc_info is not None and "the job's stop broke" in str(line.exc_info[1])
    finally:
        store.release.set()
        await clock.run_out(leases.shut_down())


async def test_the_leases_keep_time_on_the_real_monotonic_clock_unless_given_one() -> None:
    """Production passes no clock: the holder's count is the process's own monotonic time and its waits the loop's
    sleep, as before the clock was injectable. A renewal comes with nothing but real time passing."""
    defaults = inspect.signature(JobLeases).parameters
    assert defaults["clock"].default is time.monotonic and defaults["sleep"].default is asyncio.sleep
    store = ClockedStore()
    storage = EvalStorage(store)
    # Renewed every 2 s on real time: a stall of up to 4 s before the first renewal still leaves it lease to renew,
    # so this one test on wall time does not race a loaded runner as the 1-3 s leases did.
    leases = JobLeases(storage, lease_s=6.0)
    try:
        _seeded_run(storage, "run-real", off_loop(leases.grant))
        leases.hold(RUN_JOB, "run-real", TOYHOST_SCOPE, cancel=lambda _reason: None, stop=lambda: None)
        store.at = T0 + timedelta(seconds=1)  # a renewal extends the lease from here; the grant was from T0

        await until(lambda: off_loop(_stored_run, storage, "run-real")[0].lease == _renewed_from(leases, store.at))
    finally:
        await leases.shut_down()


def _renewed_from(leases: JobLeases, at: datetime) -> JobLease:
    """The lease a renewal by ``leases`` at the store's time ``at`` writes."""
    return JobLease(holder=leases.holder_id, expires_at=(at + timedelta(seconds=leases.lease_s)).isoformat())


def test_the_kernel_keeps_its_leases_by_the_numbers_the_schema_defines() -> None:
    leases = kernel.JobLeases(kernel.EvalStorage(InMemoryDocumentStore()))

    assert leases.lease_s == schema.DEFAULT_JOB_LEASE_S
    assert leases.renew_every_s == schema.DEFAULT_JOB_LEASE_S * schema.JOB_LEASE_RENEWAL_FRACTION
    # Read off the module: the name it binds from the schema is the one asserted here, not one it exports.
    assert getattr(job_leases, "LEASE_POOL_WORKERS") is schema.LEASE_POOL_WORKERS, "the pool's width is the schema's"
    assert not {"DEFAULT_JOB_LEASE_S", "LEASE_POOL_WORKERS"} & set(kernel.__all__), "defined once, exported from schema"


def test_a_take_up_writes_its_reopened_record_under_a_new_lease_only_while_the_record_is_as_it_read_it() -> None:
    """The one read and the one write every take-up makes, of a run, a sweep or a launch."""
    storage = EvalStorage(InMemoryDocumentStore())
    leases = JobLeases(storage)
    storage.save_eval_run(make_eval_run(id="r-1", scope_id=TOYHOST_SCOPE, status="cancelled"))

    read, etag = job_leases.read_to_take_up(storage, RUN_JOB, "r-1", TOYHOST_SCOPE)
    assert read is not None and etag is not None
    job_leases.write_reopened(storage, RUN_JOB, read, leases=leases, etag=etag, epoch=3)

    assert read.lease is not None and (read.lease.holder, read.lease.epoch) == (leases.holder_id, 3)
    stored = storage.load_eval_run("r-1", TOYHOST_SCOPE)
    assert stored is not None and stored.lease == read.lease
    with pytest.raises(ConflictError, match="run 'r-1' changed while it was being taken up") as moved:
        job_leases.write_reopened(storage, RUN_JOB, read, leases=leases, etag=etag, epoch=4)
    assert moved.value.remedy.startswith("read it with job_poll")
    assert job_leases.reopened_job_fields() is not job_leases.reopened_job_fields(), "a new mapping each call"
