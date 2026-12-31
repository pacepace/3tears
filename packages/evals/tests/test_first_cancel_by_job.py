"""What a first ``job_cancel`` does to each job the engine starts: a run, a launch or a sweep drains, every other stops.

Every long-running action's happy path starts its real job over the judged conformance host, held at its first model
call; the job is cancelled once and read while that call is still out. A job that drains is still running then, and ends
once the call returns; a job that does not has ended without it. The actions are read off the catalogue, so one added
without a place here fails. ``docs/serving.md`` ("A cancel drains, then cuts") tells a host which are which.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import pytest

from threetears.evals.actions import ConformanceStage, eval_catalogue
from threetears.evals.ops import JobsStarted, OpsHost, job_cancel, job_poll, start_action_job
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.testing import CompletionGuard
from packages.evals.tests.jobs_conformance_support import CONFORMANCE_SCOPE, conformance_host
from packages.evals.tests.lease_support import until
from packages.evals.tests.off_loop import off_loop

#: The kinds of job a first cancel drains: those that run cells.
_DRAINS = frozenset({"run", "launch", "sweep"})

_LONG_RUNNING = sorted(action.name for action in eval_catalogue().actions if action.long_running)


@dataclass
class _HoldingGuard(CompletionGuard):
    """A guard that says when a job's model call has reached it, and holds it there while a call is running."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)

    async def after_the_call(self, where: str) -> None:
        """Note the call, then hold it as the guard does."""
        self.reached.set()
        await super().after_the_call(where)


async def _ended(host: OpsHost, job_id: str) -> None:
    """Wait until the job has ended."""
    async with asyncio.timeout(10):
        while not (await job_poll(host, job_id, CONFORMANCE_SCOPE)).done:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("name", _LONG_RUNNING)
async def test_a_first_cancel_drains_a_job_that_runs_cells_and_stops_every_other(name: str) -> None:
    guard = _HoldingGuard(call_return_timeout_s=60.0)
    built = off_loop(conformance_host, guard)
    (action,) = [action for action in eval_catalogue().actions if action.name == name]
    assert action.happy_path is not None, f"{name} starts jobs and declares no happy path"
    params = await action.happy_path(ConformanceStage(host=built.host, caller=built.caller, sample=built.sample))
    guard.reached.clear()
    guard.call_started()  # held from here: the happy path's own launches have run
    started = await action.handler(built.host, built.caller, action.params.model_validate(dict(params)))
    assert isinstance(started, JobsStarted)
    job = started.jobs[0]
    await until(guard.reached.is_set)

    asked = await job_cancel(built.host, job.job_id, CONFORMANCE_SCOPE)
    assert asked.cancel_requested_at is not None, "the poll says a cancel was asked"
    if job.kind in _DRAINS:
        await asyncio.sleep(0.05)
        assert (await job_poll(built.host, job.job_id, CONFORMANCE_SCOPE)).state == "running", "its cell finishes"
        guard.call_returned()
    await _ended(built.host, job.job_id)

    ended = await job_poll(built.host, job.job_id, CONFORMANCE_SCOPE)
    assert ended.state == "cancelled", (job.kind, ended.detail)
    assert ended.cancel_requested_at == asked.cancel_requested_at


async def test_a_first_cancel_stops_a_host_action_s_job() -> None:
    """A host's own action (a drafted rubric, say) is one awaited piece of work, stopped where it waits."""

    class _Drafted(EvalBaseModel):
        text: str

    drafting = asyncio.Event()

    async def draft() -> _Drafted:
        drafting.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the draft is cancelled while it waits")

    host = off_loop(conformance_host, CompletionGuard()).host
    (job,) = (await start_action_job(host, CONFORMANCE_SCOPE, action="rubric_propose", run=draft, budget_s=60.0)).jobs
    await drafting.wait()

    await job_cancel(host, job.job_id, CONFORMANCE_SCOPE)
    await _ended(host, job.job_id)

    assert (await job_poll(host, job.job_id, CONFORMANCE_SCOPE)).state == "cancelled"
