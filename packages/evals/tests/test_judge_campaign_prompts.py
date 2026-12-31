"""A judge campaign asks each criterion with the prompt the scope uses for it, and says which.

An arm that named no config for a criterion asked it with the engine's built-in prompt, where every other judged run
asks it with the scope's active config, and neither the launch nor its estimate said so: a host read 71 of 75 as its own
prompt's agreement with its people, and its prompt's was 75 of 75. A launch now settles what it leaves out as it plans:

- **a criterion left out is asked with the scope's active config**, and the run records the config's id;
- **``"builtin"`` asks the engine's prompt**, which a run records as it always did, by leaving the criterion out, so a
  run asked by it is the same arm as one stored before;
- **the launch and its estimate name the prompt of every criterion**, and so does the run once stored;
- **a config pinning another model than the arm's is refused**, before anything is spent;
- **a run taken up again asks what it recorded**, whatever has become active since.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from collections.abc import Callable
from typing import Any

import pytest

from threetears.evals.analysis import summarize_run
from threetears.evals.kernel import (
    JUDGE_KIND,
    JUDGE_KIND_CONTRACT,
    JudgeCase,
    JudgeCaseSource,
    JudgeKindOverlays,
    ValidationFailedError,
    judge_case_payload,
)
from threetears.evals.ops import (
    LaunchArguments,
    OpsHost,
    SweepArguments,
    SweepArm,
    job_cancel,
    job_resume,
    launch_estimate,
    sweep_launch,
)
from threetears.evals.ops.lenses import estimate_text
from threetears.evals.run import (
    ArmPrice,
    ArmQuote,
    LaunchGroup,
    LaunchHost,
    LaunchRequest,
    admit_launch,
    launch_as_group,
    launchable_judge_kind,
    start_run,
)
from threetears.evals.schema import (
    EvalRun,
    EvalTemplate,
    EvalTestCase,
    JudgeConfig,
    JudgedArtifact,
    JudgeEvidence,
    RubricDim,
)
from threetears.evals.schema.models import TRANSCRIPT_DIM_ID

from packages.evals.tests.bound_client_support import BoundClientDouble
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE
from packages.evals.tests.fixtures.toyhost.host import with_registry
from packages.evals.tests.fixtures.toyhost.judge import ToyJudgeCompletion
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS, toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import settled
from packages.evals.tests.resume_support import resumed_run

_MODEL = "judge-under-test"
_TEMPLATE_ID = "judge_calibration"
_TONE = "reply.tone"
_BREVITY = "reply.brevity"
_OURS = "Score it as this host's reviewers do."


class _RecordingJudge(BoundClientDouble):
    """A judge client that answers every criterion a 3 at $0.30, and records the system prompt of every call."""

    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []
        self.on_first_call: Callable[[], None] | None = None
        #: When set, every call waits here until it is set, so a test can hold a run part-way.
        self.held: asyncio.Event | None = None

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del system, user, response_format
        return 0.01

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        del user, response_format
        match = re.search(r'the single key "(.+?)"', system)
        assert match is not None
        self.asked.append((match.group(1), system))
        if self.on_first_call is not None:
            first, self.on_first_call = self.on_first_call, None
            first()
        if self.held is not None:
            await self.held.wait()
        return ToyJudgeCompletion(
            content=json.dumps({"reasoning": "read it", "criteria_scores": {match.group(1): 3}}),
            input_tokens=100,
            output_tokens=40,
            cost_usd=0.3,
            model=_MODEL,
            price_source="toyhost_script",
        )

    async def aclose(self) -> None:
        """Nothing to release."""

    def prompts(self, dim: str) -> set[bool]:
        """Whether this host's own prompt asked ``dim``, over every call that asked it."""
        return {_OURS in system for asked, system in self.asked if asked == dim}


def _case(index: int, dim: str) -> EvalTestCase:
    case = JudgeCase(
        dim=dim,
        scale="ordinal",
        criterion=None
        if dim == TRANSCRIPT_DIM_ID
        else RubricDim(name=dim, description="warm and plain", scale="ordinal", judge="builtin"),
        intent="Answer the member's question.",
        judged_artifact=JudgedArtifact.TRANSCRIPT,
        evidence=JudgeEvidence(case_material="The member asked about the schedule.", artifact=f"reply {index}"),
        source=JudgeCaseSource(run_id="source-run", result_id=f"result-{index}", test_case_id=f"source-case-{index}"),
    )
    return EvalTestCase(
        id=f"judge-case-{index}",
        scope_id=TOYHOST_SCOPE,
        template_id=_TEMPLATE_ID,
        variation_params={},
        host_payload=judge_case_payload(case),
    )


class _Campaign:
    """The toy host launching the judge kind over four cases, two of the transcript and two of tone."""

    def __init__(self, *, enforced: bool = True) -> None:
        self.judge = _RecordingJudge()
        self.quotes: list[ArmQuote] = []
        settings = TOYHOST_LAUNCH_SETTINGS.model_copy(
            update={"enforcement_enabled": enforced, "max_concurrent_cells": 1}
        )
        profile = toyhost_profile()
        toy, _ = toyhost_launch_host(
            profile=dataclasses.replace(
                profile, kinds=(*profile.kinds, dataclasses.replace(JUDGE_KIND_CONTRACT, seats=None))
            ),
            clients=lambda _role, _model, *, temperature=None: self.judge,
            settings=lambda: settings,
        )

        def priced(quote: ArmQuote) -> ArmPrice:
            self.quotes.append(quote)
            return ArmPrice(predicted_usd=0.02, basis="from earlier runs")

        holder: list[LaunchHost] = []
        self.host: LaunchHost = dataclasses.replace(
            toy,
            eval_host=with_registry(toy.eval_host, {JUDGE_KIND: launchable_judge_kind(lambda: holder[0])}),
            launch_pricer=priced,
        )
        holder.append(self.host)
        self.storage = self.host.eval_host.storage
        self.template = EvalTemplate(
            id=_TEMPLATE_ID,
            scope_id=TOYHOST_SCOPE,
            name="judge calibration",
            intent="Score as a person would.",
            candidate_kind=JUDGE_KIND,
        )
        self.storage.save_template(self.template)
        for index, dim in enumerate((TRANSCRIPT_DIM_ID, _TONE, TRANSCRIPT_DIM_ID, _TONE)):
            self.storage.save_test_case(_case(index, dim))

    def approve(self, *, dim: str = TRANSCRIPT_DIM_ID, model: str = "") -> JudgeConfig:
        """Store this host's own prompt for ``dim``, which makes it the scope's active one."""
        config = JudgeConfig(
            scope_id=TOYHOST_SCOPE, name="our reviewers", rubric_dim_id=dim, prompt_template=_OURS, model=model
        )
        self.storage.save_judge_config(config)
        return config

    def arguments(self, overlays: dict[str, Any] | None = None, *, cap_usd: float = 3.0) -> dict[str, Any]:
        return {
            "template_id": _TEMPLATE_ID,
            "subject_id": "the judge",
            "models": [_MODEL],
            "k_runs": 1,
            "max_cost_usd": cap_usd,
            "overlays": overlays,
        }

    async def launched(self, overlays: dict[str, Any] | None = None, *, cap_usd: float = 3.0) -> EvalRun:
        [run] = await start_run(self.host, **self.arguments(overlays, cap_usd=cap_usd), scope_id=TOYHOST_SCOPE)
        return await self.ended(run.id)

    async def ended(self, run_id: str) -> EvalRun:
        async with asyncio.timeout(10):
            while self.host.job_manager.is_active(run_id):
                await asyncio.sleep(0.01)
        run = off_loop(self.storage.load_eval_run, run_id, TOYHOST_SCOPE)
        assert run is not None
        return run


async def test_a_criterion_the_launch_leaves_out_is_asked_with_the_scopes_active_config_and_the_run_names_it() -> None:
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve)

    run = await campaign.launched()

    assert campaign.judge.prompts(TRANSCRIPT_DIM_ID) == {True}, "asked with this host's own prompt"
    assert campaign.judge.prompts(_TONE) == {False}, "the scope has no config for it"
    assert run.overlays["config_ids"] == {TRANSCRIPT_DIM_ID: ours.id}
    assert campaign.quotes[-1].overlays["config_ids"] == {TRANSCRIPT_DIM_ID: ours.id}, "priced as it is asked"
    summary = off_loop(summarize_run, campaign.host.eval_host, run.id, TOYHOST_SCOPE)
    assert summary.judge_config_ids == {TRANSCRIPT_DIM_ID: ours.id}
    assert (
        f"judge configs: '{ours.id}' for {TRANSCRIPT_DIM_ID}; a criterion with none is asked with the engine's built-in "
        "prompt" in summary.render()
    )


async def test_the_launch_and_its_estimate_name_the_prompt_every_criterion_is_asked_with() -> None:
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve)
    said = (
        f"The judge is asked with this scope's active judge config for {TRANSCRIPT_DIM_ID} ('{ours.id}', 'our "
        f"reviewers'); with the engine's built-in prompt for {_TONE}, which this scope has no active judge config for"
    )

    estimate = await launch_estimate(
        OpsHost(launch=campaign.host), LaunchArguments(**campaign.arguments()), TOYHOST_SCOPE
    )
    admitted = await admit_launch(campaign.host, **campaign.arguments(), scope_id=TOYHOST_SCOPE)

    assert estimate.notices == [said]
    assert f"note: {said}" in estimate_text(estimate)
    assert admitted.notices == (said,)
    await admitted.discard()


async def test_builtin_asks_the_engines_prompt_and_is_the_arm_a_run_naming_none_was() -> None:
    before = await off_loop(_Campaign).launched()
    campaign = off_loop(_Campaign)
    off_loop(campaign.approve)

    run = await campaign.launched({"config_ids": {TRANSCRIPT_DIM_ID: "builtin"}})

    assert campaign.judge.prompts(TRANSCRIPT_DIM_ID) == {False}
    assert run.overlays == before.overlays == JudgeKindOverlays().model_dump(mode="json")
    assert run.variant_levers == before.variant_levers, "one arm with every run stored before"
    summary = off_loop(summarize_run, campaign.host.eval_host, run.id, TOYHOST_SCOPE)
    assert "asked with the engine's built-in prompt on every criterion" in summary.render()


async def test_an_active_config_pinning_another_model_is_refused_before_anything_is_spent() -> None:
    campaign = off_loop(_Campaign)
    pinned = off_loop(campaign.approve, model="another-judge")

    with pytest.raises(ValidationFailedError) as refused:
        await campaign.launched()

    assert f"'{pinned.id}' ('our reviewers'), pins model 'another-judge'" in refused.value.message
    assert "launch the arm on 'another-judge'" in refused.value.remedy and "'builtin'" in refused.value.remedy
    assert campaign.judge.asked == [] and off_loop(campaign.storage.query_eval_runs, TOYHOST_SCOPE) == []
    assert (await campaign.launched({"config_ids": {TRANSCRIPT_DIM_ID: "builtin"}})).status == "completed"


async def test_a_config_named_for_a_criterion_no_case_asks_is_said() -> None:
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve, dim=_BREVITY)

    admitted = await admit_launch(
        campaign.host, **campaign.arguments({"config_ids": {_BREVITY: ours.id}}), scope_id=TOYHOST_SCOPE
    )

    assert admitted.notices[1] == (
        f"config_ids names '{_BREVITY}', which no case of this launch asks, so nothing is asked with it; the cases ask "
        f"'{TRANSCRIPT_DIM_ID}', '{_TONE}'"
    )
    await admitted.discard()


async def test_a_run_taken_up_again_asks_what_it_recorded_whatever_is_active_now() -> None:
    campaign = off_loop(_Campaign)
    stopped = await campaign.launched(cap_usd=0.1)
    assert stopped.status == "budget_stopped" and len(campaign.judge.asked) < 4
    off_loop(campaign.approve)
    campaign.judge.asked.clear()

    await resumed_run(campaign.host, stopped.id, TOYHOST_SCOPE, max_cost_usd=3.0)
    run = await campaign.ended(stopped.id)

    assert run.status == "completed" and run.overlays == stopped.overlays
    assert campaign.judge.asked and not any(_OURS in system for _dim, system in campaign.judge.asked)


async def test_a_host_launching_an_arm_it_did_not_plan_has_its_prompts_settled_too() -> None:
    campaign = off_loop(_Campaign, enforced=False)
    ours = off_loop(campaign.approve)
    host = campaign.host
    settings = host.settings()

    async def form() -> tuple[LaunchGroup, None]:
        return LaunchGroup([_MODEL]), None

    async def prepare(group: LaunchGroup, _formed: None) -> list[EvalRun]:
        request = LaunchRequest(
            template=campaign.template,
            kind=JUDGE_KIND,
            subject_id="the judge",
            candidate_model=_MODEL,
            k_runs=1,
            scope_id=TOYHOST_SCOPE,
            n_variations=0,
            variation_model=None,
            judge_model=None,
            judge_config_ids=None,
            simulator_model=None,
            cassette_mode="off",
            cassette_corpus_id=None,
            overlays=JudgeKindOverlays(),
            kind_spec=None,
            max_cost_usd=None,
            max_metered_calls=None,
            apparatus_settings={"reviewer_pool": "pool-a"},
            generation_budget=None,
            arm_plan=None,
            arm_price=None,
            launch_group=group,
            settings=settings,
        )
        return [await host.kinds[JUDGE_KIND].launch(request)]

    [run] = await launch_as_group(host, 1, settings=settings, form=form, prepare=prepare, event="t")

    assert (await campaign.ended(run.id)).overlays["config_ids"] == {TRANSCRIPT_DIM_ID: ours.id}
    assert campaign.judge.prompts(TRANSCRIPT_DIM_ID) == {True}


def _sweep(*arms: SweepArm) -> SweepArguments:
    return SweepArguments(
        template_id=_TEMPLATE_ID,
        subject_id="the judge",
        campaign_name="our prompt",
        campaign_behavior="judge agreement",
        k_runs=1,
        max_cost_usd=3.0,
        arm_schedule="sequential",
        arms=list(arms),
    )


async def _swept(campaign: _Campaign, job_id: str, campaign_id: str) -> list[EvalRun]:
    assert (await settled(OpsHost(launch=campaign.host), job_id)).state == "completed"
    stored = off_loop(campaign.storage.load_campaign, campaign_id, TOYHOST_SCOPE)
    assert stored is not None
    return off_loop(campaign.storage.load_eval_runs, stored.run_ids, TOYHOST_SCOPE)


async def test_a_sweep_says_which_arm_asks_which_prompt() -> None:
    """One arm on the scope's prompt beside one on the engine's: told with no arm named, the two contradict each other."""
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve)

    started = await sweep_launch(
        OpsHost(launch=campaign.host),
        _sweep(
            SweepArm(model=_MODEL, label="ours"),
            SweepArm(model=_MODEL, label="theirs", overlays={"config_ids": {TRANSCRIPT_DIM_ID: "builtin"}}),
        ),
        TOYHOST_SCOPE,
        created_by="agent:test",
    )

    untold = f"with the engine's built-in prompt for {_TONE}, which this scope has no active judge config for"
    assert started.notices == [
        f"arm 'ours': The judge is asked with this scope's active judge config for {TRANSCRIPT_DIM_ID} ('{ours.id}', "
        f"'our reviewers'); {untold}",
        f"arm 'theirs': The judge is asked with the engine's built-in prompt for {TRANSCRIPT_DIM_ID}, as the launch "
        f"names; {untold}",
    ]
    (job,) = started.jobs
    runs = await _swept(campaign, job.job_id, job.target_id)
    assert [run.overlays["config_ids"] for run in runs] == [{TRANSCRIPT_DIM_ID: ours.id}, {}]


async def test_a_sweeps_later_arm_asks_the_prompts_it_was_announced_with_whatever_is_approved_meanwhile() -> None:
    """Two arms that differ in temperature alone, one after another. Configs approved while the first runs, one for a
    criterion that had one and one for a criterion that had none, are not asked by the second: its reading would differ
    by the prompt too."""
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve)

    def approve_more() -> None:
        campaign.approve()
        campaign.approve(dim=_TONE)

    campaign.judge.on_first_call = lambda: off_loop(approve_more)
    started = await sweep_launch(
        OpsHost(launch=campaign.host),
        _sweep(
            SweepArm(model=_MODEL, label="cool", overlays={"temperature": 0.0}),
            SweepArm(model=_MODEL, label="warm", overlays={"temperature": 1.0}),
        ),
        TOYHOST_SCOPE,
        created_by="agent:test",
    )

    assert len(started.notices) == 1 and started.notices[0].startswith("The judge is asked"), "one of both arms"
    (job,) = started.jobs
    runs = await _swept(campaign, job.job_id, job.target_id)
    active = off_loop(campaign.storage.load_active_judge_config, TRANSCRIPT_DIM_ID, TOYHOST_SCOPE)
    assert active is not None and active.id != ours.id, "another config was approved while the first arm ran"
    assert [run.overlays for run in runs] == [
        {"config_ids": {TRANSCRIPT_DIM_ID: ours.id}, "temperature": temperature} for temperature in (0.0, 1.0)
    ]


async def test_a_sweep_taken_up_again_names_the_arm_and_asks_the_prompts_it_was_announced_with() -> None:
    """Cancelled while its first arm runs, with another config approved before it is taken up: the arm that never
    launched still asks what the sweep announced, and the take-up says so of that arm."""
    campaign = off_loop(_Campaign)
    ours = off_loop(campaign.approve)
    campaign.judge.held = asyncio.Event()
    host = OpsHost(launch=campaign.host)
    (job,) = (
        await sweep_launch(
            host,
            _sweep(
                SweepArm(model=_MODEL, label="cool", overlays={"temperature": 0.0}),
                SweepArm(model=_MODEL, label="warm", overlays={"temperature": 1.0}),
            ),
            TOYHOST_SCOPE,
            created_by="agent:test",
        )
    ).jobs
    async with asyncio.timeout(10):
        while not campaign.judge.asked:
            await asyncio.sleep(0.01)
    # The first cancel lets the cells in flight finish: held, they keep the arm running. The second cuts them.
    await job_cancel(host, job.job_id, TOYHOST_SCOPE)
    await asyncio.sleep(0.05)
    await job_cancel(host, job.job_id, TOYHOST_SCOPE)
    assert (await settled(host, job.job_id)).state == "cancelled"
    campaign.judge.held.set()
    async with asyncio.timeout(10):
        while campaign.host.job_manager.is_task_active(job.job_id.removeprefix("sweep:")):
            await asyncio.sleep(0.01)
    off_loop(campaign.approve)

    started = await job_resume(host, job.job_id, TOYHOST_SCOPE)

    (told,) = started.notices
    assert told.startswith("arm 'warm': The judge is asked with ") and f"{TRANSCRIPT_DIM_ID} ('{ours.id}')" in told
    runs = await _swept(campaign, job.job_id, job.target_id)
    assert [run.overlays["config_ids"] for run in runs] == [{TRANSCRIPT_DIM_ID: ours.id}] * 2
