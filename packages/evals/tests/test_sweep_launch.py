"""A sweep: arms that differ beyond the model, launched by one call into one campaign (#632, #841).

A toy host launches three arms differing in overlays with one call: by default as one interleaved launch, and asked
to, one at a time, where it cancels part-way and finds the finished runs already members of the campaign.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from threetears.evals.actions import Caller
from threetears.evals.kernel import EvalStorage, EvalSweep, ValidationFailedError
from threetears.evals.ops import (
    JobStatus,
    JobsStarted,
    OpsHost,
    SweepArguments,
    SweepArm,
    job_cancel,
    job_poll,
    sweep_launch,
)
from threetears.evals.providers.failures import error_from_response
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.kind import TOY_SCRIPTS, ScriptedExtractionClient
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop

STYLES = ("terse", "standard", "verbose")


class _DecliningClient(ScriptedExtractionClient):
    """The toy extractor's client, whose provider declines every call to the models in ``declines``.

    The decline is OpenRouter's answer for a model no allowed provider serves: a 503 every time.
    """

    def __init__(self, scripts: Any, *, declines: frozenset[str]) -> None:
        super().__init__(scripts)
        self.declines = declines

    async def extract(self, request: Any) -> Any:
        if request.model in self.declines:
            raise error_from_response("openrouter", 503, json.dumps({"error": {"code": 503, "message": _ROUTING}}))
        return await super().extract(request)


_ROUTING = "No allowed providers are available for the selected model."


def _host(*, latency_s: float, declines: frozenset[str] = frozenset()) -> tuple[OpsHost, EvalStorage]:
    storage = EvalStorage(InMemoryDocumentStore())
    storage.save_template(toyhost_template())
    client = _DecliningClient(
        tuple(type(script)(**{**vars(script), "latency_s": latency_s}) for script in TOY_SCRIPTS), declines=declines
    )
    launch, _client = toyhost_launch_host(storage=storage, client=client)
    return OpsHost(launch=launch), storage


def _sweep(**overrides: Any) -> SweepArguments:
    fields: dict[str, Any] = {
        "template_id": toyhost_template().id,
        "subject_id": TOYHOST_SUBJECT.subject_id,
        "campaign_name": "prompt styles",
        "campaign_behavior": "extraction accuracy",
        "k_runs": 1,
        "arms": [SweepArm(model=RUN_MODELS[0], label=style, overlays={"prompt_style": style}) for style in STYLES],
        **overrides,
    }
    return SweepArguments(**fields)


async def _watch(host: OpsHost, job_id: str, until: Any, executing: list[int]) -> JobStatus:
    """Poll a sweep until ``until(status)`` holds, sampling how many runs execute at once."""
    async with asyncio.timeout(20):
        while True:
            executing.append(host.launch.job_manager.executing_count)
            status = await job_poll(host, job_id, TOYHOST_SCOPE)
            if until(status):
                return status
            await asyncio.sleep(0.005)


async def test_a_three_arm_sweep_runs_its_arms_one_at_a_time_into_its_campaign() -> None:
    host, storage = off_loop(_host, latency_s=0.02)

    started = await sweep_launch(host, _sweep(arm_schedule="sequential"), TOYHOST_SCOPE, created_by="agent:test")
    (job,) = started.jobs
    assert job.kind == "sweep" and job.job_id.startswith("sweep:")
    executing: list[int] = []
    done = await _watch(host, job.job_id, lambda status: status.done, executing)

    assert (done.state, done.progress["arms_finished"]) == ("completed", 3)
    assert max(executing) == 1, "the arms ran one after another"
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None and done.campaign_id == campaign.id
    runs = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert [run.overlays["prompt_style"] for run in runs] == list(STYLES), "each arm ran its own overlays"
    assert {run.status for run in runs} == {"completed"}
    assert {run.arm_schedule for run in runs} == {"sequential"}, "each arm's run says its arms ran one after another"


async def test_a_sweep_by_default_runs_its_arms_as_one_interleaved_launch() -> None:
    host, storage = off_loop(_host, latency_s=0.0)

    (job,) = (await sweep_launch(host, _sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    done = await _watch(host, job.job_id, lambda status: status.done, [])

    assert (done.state, done.progress["arms_finished"]) == ("completed", 3)
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    runs = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert [run.overlays["prompt_style"] for run in runs] == list(STYLES)
    assert len({run.launch_group_id for run in runs}) == 1, "every arm started in one launch"
    assert {run.arm_schedule for run in runs} == {"interleaved"}
    assert len({run.judge_model for run in runs}) == 1, "the launch resolved one judge for every arm"


async def test_cancelling_part_way_stops_the_arm_in_flight_and_keeps_the_finished_ones_as_members() -> None:
    host, storage = off_loop(_host, latency_s=0.05)
    (job,) = (await sweep_launch(host, _sweep(arm_schedule="sequential"), TOYHOST_SCOPE, created_by="agent:test")).jobs
    executing: list[int] = []

    second_running = await _watch(
        host,
        job.job_id,
        lambda status: status.progress.get("arms", {}).get("standard") == "running",
        executing,
    )
    assert second_running.progress["arms"] == {"terse": "completed", "standard": "running", "verbose": "not_launched"}
    # The first cancel lets the arm's cells in flight finish (each takes 50 ms); the second, landing meanwhile, cuts them.
    await job_cancel(host, job.job_id, TOYHOST_SCOPE)
    await asyncio.sleep(0.01)
    await job_cancel(host, job.job_id, TOYHOST_SCOPE)
    ended = await _watch(host, job.job_id, lambda status: status.done, executing)

    assert ended.state == "cancelled"
    assert ended.progress["arms"] == {"terse": "completed", "standard": "cancelled", "verbose": "not_launched"}
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    members = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert [(run.overlays["prompt_style"], run.status) for run in members] == [
        ("terse", "completed"),
        ("standard", "cancelled"),
    ], "the finished arm and the one cut short are already members; the arm never launched is not"
    with pytest.raises(ValidationFailedError, match="nothing to cancel"):
        await job_cancel(host, job.job_id, TOYHOST_SCOPE)


async def test_a_concurrent_sweep_runs_arms_side_by_side() -> None:
    host, _storage = off_loop(_host, latency_s=0.05)
    (job,) = (await sweep_launch(host, _sweep(arm_schedule="concurrent"), TOYHOST_SCOPE, created_by="agent:test")).jobs
    executing: list[int] = []
    done = await _watch(host, job.job_id, lambda status: status.done, executing)
    assert done.state == "completed"
    assert max(executing) > 1


async def test_an_arm_its_launch_would_refuse_refuses_the_sweep_before_anything_is_created() -> None:
    host, storage = off_loop(_host, latency_s=0.0)
    arms = [
        SweepArm(model=RUN_MODELS[0], label="ok", overlays={"prompt_style": "terse"}),
        SweepArm(model=RUN_MODELS[0], label="bad", overlays={"prompt_style": "shouting"}),
    ]
    with pytest.raises(ValidationFailedError, match="arm 'bad' would be refused"):
        await sweep_launch(host, _sweep(arms=arms), TOYHOST_SCOPE, created_by="agent:test")
    assert (
        off_loop(storage.list_campaigns, TOYHOST_SCOPE) == [] and off_loop(storage.query_eval_runs, TOYHOST_SCOPE) == []
    )


@pytest.mark.parametrize("schedule", ["interleaved", "sequential"])
async def test_a_sweep_stating_decision_records_it_on_every_arms_run(schedule: str) -> None:
    host, storage = off_loop(_host, latency_s=0.0)

    (job,) = (
        await sweep_launch(
            host, _sweep(arm_schedule=schedule, spend_mode="decision"), TOYHOST_SCOPE, created_by="agent:test"
        )
    ).jobs
    done = await _watch(host, job.job_id, lambda status: status.done, [])

    assert done.state == "completed"
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    runs = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert len(runs) == 3 and {run.spend_mode for run in runs} == {"decision"}
    sweep, _etag = off_loop(storage.load_job_record, EvalSweep, job.job_id.removeprefix("sweep:"), TOYHOST_SCOPE)
    assert sweep is not None and sweep.arguments is not None and sweep.arguments.spend_mode == "decision", (
        "a take-up launches under it"
    )


async def test_a_sweep_stating_no_spend_mode_records_apparatus_as_it_always_did() -> None:
    host, storage = off_loop(_host, latency_s=0.0)

    (job,) = (await sweep_launch(host, _sweep(), TOYHOST_SCOPE, created_by="agent:test")).jobs
    await _watch(host, job.job_id, lambda status: status.done, [])

    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    runs = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert {run.spend_mode for run in runs} == {"apparatus"}


async def test_a_sweep_stating_monitoring_is_refused_as_run_launch_refuses_it_before_anything_is_created() -> None:
    host, storage = off_loop(_host, latency_s=0.0)

    with pytest.raises(ValidationFailedError, match="states spend mode 'monitoring', which only a schedule's tick"):
        await sweep_launch(host, _sweep(spend_mode="monitoring"), TOYHOST_SCOPE, created_by="agent:test")
    assert (
        off_loop(storage.list_campaigns, TOYHOST_SCOPE) == [] and off_loop(storage.query_eval_runs, TOYHOST_SCOPE) == []
    )


def test_latency_under_test_refuses_arms_run_at_once_as_the_sweep_is_named() -> None:
    with pytest.raises(ValueError, match="one after another"):
        _sweep(measure_latency=True, arm_schedule="interleaved")
    assert _sweep(measure_latency=True).schedule == "sequential"


def test_two_arms_that_are_one_condition_are_refused() -> None:
    same = SweepArm(model=RUN_MODELS[0], overlays={"prompt_style": "terse"})
    with pytest.raises(ValueError, match="one arm measured twice"):
        _sweep(arms=[same, same.model_copy(update={"label": "again"})])


async def test_the_action_launches_a_sweep_from_flat_parameters() -> None:
    from threetears.evals.actions import eval_catalogue

    host, _storage = off_loop(_host, latency_s=0.0)
    action = eval_catalogue().get("sweep_launch")
    assert action is not None
    params = action.params.model_validate(
        {
            "template_id": toyhost_template().id,
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "campaign_name": "styles",
            "campaign_behavior": "accuracy",
            "k_runs": 1,
            "arms": [{"model": RUN_MODELS[0], "overlays": {"prompt_style": style}} for style in STYLES[:2]],
        }
    )
    started = await action.handler(host, Caller(scope_id=TOYHOST_SCOPE, identity="agent:test"), params)
    assert isinstance(started, JobsStarted)
    (job,) = started.jobs
    done = await _watch(host, job.job_id, lambda status: status.done, [])
    assert done.state == "completed" and done.progress["arms_total"] == 2


async def test_an_arm_whose_run_fails_ends_the_sweep_launching_nothing_after_it() -> None:
    host, storage = off_loop(_host, latency_s=0.0)
    arms = [
        # No script covers this model, so every cell of its run raises and the run ends failed: a harness fault.
        SweepArm(model="extractor-unscripted", label="broken"),
        SweepArm(model=RUN_MODELS[0], label="fine"),
    ]
    # A cap the sweep names, so the unpriceable arm is admitted under it rather than refused up front.
    sweep = _sweep(arms=arms, max_cost_usd=1.0, arm_schedule="sequential")
    (job,) = (await sweep_launch(host, sweep, TOYHOST_SCOPE, created_by="t")).jobs
    done = await _watch(host, job.job_id, lambda status: status.done, [])

    assert done.state == "failed"
    assert done.detail is not None and "arm 'broken'" in done.detail and "ended failed" in done.detail
    assert done.progress["arms"] == {"broken": "failed", "fine": "not_launched"}
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None and len(campaign.run_ids) == 1
    (broken,) = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert broken.failed_because is None, "a run that failed for another reason records no reason a sweep goes on past"


@pytest.mark.parametrize("schedule", ["sequential", "interleaved"])
async def test_an_arm_that_measured_nothing_fails_alone_and_the_sweep_goes_on(schedule: str) -> None:
    """One model no allowed provider serves measures nothing; its run fails, and the other arms still run."""
    host, storage = off_loop(_host, latency_s=0.0, declines=frozenset({RUN_MODELS[1]}))
    arms = [
        SweepArm(model=RUN_MODELS[1], label="misrouted"),
        SweepArm(model=RUN_MODELS[0], label="fine"),
    ]
    (job,) = (await sweep_launch(host, _sweep(arms=arms, arm_schedule=schedule), TOYHOST_SCOPE, created_by="t")).jobs
    done = await _watch(host, job.job_id, lambda status: status.done, [])

    assert done.state == "completed"
    assert done.progress["arms"] == {"misrouted": "failed", "fine": "completed"}
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    runs = {run.candidate_model: run for run in off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)}
    misrouted = runs[RUN_MODELS[1]]
    assert (misrouted.status, misrouted.failed_because) == ("failed", "nothing_measured"), "the sweep reads this field"
    assert any(_ROUTING in detail for detail in misrouted.error_details)
    assert done.detail == f"arm 'misrouted' measured nothing (its run {misrouted.id} failed)"
    assert (runs[RUN_MODELS[0]].status, runs[RUN_MODELS[0]].failed_because) == ("completed", None)
