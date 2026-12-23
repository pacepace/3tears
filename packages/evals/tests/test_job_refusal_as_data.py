"""A job refused by an engine error keeps the refusal's kind and status on its record, and a poll serves them.

A refused CALL reaches a client as ``{"refusal": {"kind", "status"}}`` beside its text, so a host branches on the
kind. A job refused AFTER its call returned — a provider refusing the account its work calls on, a store failing —
ended ``failed`` with the refusal's words alone in ``detail``, so a host retrying a throttled job had to parse prose.
Its record now keeps the same pair (``refusal``, core v11), and ``job_poll`` serves it, in its JSON and its text.
"""

from __future__ import annotations

import asyncio

from pydantic import Field

from threetears.evals.actions import eval_catalogue, standard_tools
from threetears.evals.kernel import ProviderRefusedError, StorageError
from threetears.evals.kernel.campaign import EvalAnalysisAttempt
from threetears.evals.ops.jobs import analysis_job_id
from threetears.evals.run import EvalActionJob
from threetears.evals.run.job_work import action_job_work
from threetears.evals.run.job_work import start_job_work
from threetears.evals.schema import JobRefusal
from threetears.evals.schema.base import EvalBaseModel
from packages.evals.tests.factories import make_analysis_attempt
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, generate, ops_fixture, OpsFixture, settled
from packages.evals.tests.off_loop import off_loop


class _Draft(EvalBaseModel):
    """What a drafting action produces."""

    text: str = Field(description="The draft.")


async def _failing_job(raised: Exception) -> tuple[OpsFixture, str]:
    fixture = off_loop(ops_fixture)
    storage, executor = fixture.host.eval_host.storage, fixture.host.eval_host.blocking_executor

    async def draft() -> _Draft:
        raise raised

    work = action_job_work(TOYHOST_SCOPE, action="rubric_propose", run=draft, budget_s=60.0)
    await start_job_work(fixture.host.launch.job_manager, work, store=storage, executor=executor)
    return fixture, f"action:{work.record_id}"


async def test_a_job_its_provider_refused_serves_the_refusals_kind_and_status() -> None:
    fixture, job_id = await _failing_job(ProviderRefusedError("the provider throttled the account"))

    status = await settled(fixture.host, job_id)
    assert (status.state, status.refusal) == ("failed", JobRefusal(kind="provider_refused", status=502))
    stored, _ = off_loop(
        fixture.host.eval_host.storage.load_job_record, EvalActionJob, job_id.removeprefix("action:"), TOYHOST_SCOPE
    )
    assert stored is not None and stored.refusal == JobRefusal(kind="provider_refused", status=502)

    evals, _admin = eval_catalogue().mount_all(standard_tools())
    polled = await evals.call({"action": "job_poll", "job_id": job_id}, host=fixture.host, caller=CALLER)
    assert polled.structured is not None and polled.structured["refusal"] == {"kind": "provider_refused", "status": 502}
    assert "refusal: provider_refused (502)" in polled.text


async def test_each_engine_refusal_keeps_its_own_kind() -> None:
    fixture, job_id = await _failing_job(StorageError("the store is down"))
    status = await settled(fixture.host, job_id)
    assert status.refusal == JobRefusal(kind="storage_failed", status=503)


async def test_a_job_broken_by_a_defect_carries_no_refusal() -> None:
    """A defect is no refusal of the job's work: its words are the detail, and it has no kind to branch on."""
    fixture, job_id = await _failing_job(RuntimeError("a bug in the draft"))
    status = await settled(fixture.host, job_id)
    assert status.state == "failed" and status.refusal is None and "RuntimeError" in (status.detail or "")


async def test_a_generation_its_provider_refused_keeps_the_refusal_on_its_attempt() -> None:
    gate = asyncio.Event()
    fixture = off_loop(ops_fixture, gate=gate)
    (job,) = (await generate(fixture.host, fixture.campaign.id, TOYHOST_SCOPE)).jobs
    async with asyncio.timeout(10):
        while not (fixture.analysts and "analyst" in fixture.analysts[0].sessions):
            # The job builds its client and opens the analyst's session, before it is held at its first turn.
            await asyncio.sleep(0.01)
    (analyst,) = fixture.analysts
    analyst.sessions["analyst"].replies[0] = ConnectionResetError("status 529: overloaded, account acct-123")
    gate.set()

    status = await settled(fixture.host, job.job_id)
    assert (status.state, status.refusal) == ("failed", JobRefusal(kind="provider_refused", status=502))
    attempt_id = job.job_id.rpartition(":")[2]
    stored, _ = off_loop(fixture.host.eval_host.storage.load_job_record, EvalAnalysisAttempt, attempt_id, TOYHOST_SCOPE)
    assert stored is not None and stored.refusal == status.refusal
    assert "acct-123" not in (stored.error or ""), "the provider's payload stays withheld from the record"


async def test_a_refused_report_s_poll_lists_why_it_was_refused() -> None:
    """The report's faults were stored on its attempt and read by no action, so a poll said only that there were some."""
    fixture = off_loop(ops_fixture)
    refusals = ["pivots[0] names no arm of the campaign", "the summary quotes no figure"]
    attempt = make_analysis_attempt(
        scope_id=TOYHOST_SCOPE,
        campaign_id=fixture.campaign.id,
        outcome="refused",
        analysis_id=None,
        error="the report writer ended refused: the submission still had faults after the round's 3 bounces",
        refusals=refusals,
    )
    off_loop(fixture.host.eval_host.storage.save_job_record, attempt.to_dict(), if_match=None, create_only=True)

    evals, _admin = eval_catalogue().mount_all(standard_tools())
    job_id = analysis_job_id(fixture.campaign.id, attempt.id)
    polled = await evals.call({"action": "job_poll", "job_id": job_id}, host=fixture.host, caller=CALLER)

    assert polled.structured is not None and polled.structured["refusals"] == refusals
    assert polled.structured["faults"] == [], "a fault is the lease's; what the report was refused for is not one"
    assert [line for line in polled.text.splitlines() if line.startswith("refused: ")] == [
        f"refused: {why}" for why in refusals
    ]
