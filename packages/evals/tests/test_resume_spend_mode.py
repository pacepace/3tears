"""A take-up asks its kind under the mode the stored run was launched for.

A host can refuse or disclose by what a launch spends for, where a kind plans each arm (``LaunchGroup.spend_mode``). A
run taken up again is planned and priced there too, so it is asked under the mode, and the schedule, its run recorded.
Pinned on the toy host, launched, shut down part-way, and taken up from a process whose kind keeps what it reads:

- **One run** (``job_resume run:<id>``), started in a group of its own, and **a launch** (``job_resume launch:<id>``),
  whose arms are each checked in a group and then started in one, both read the stored mode and schedule: a decision's,
  and a schedule's monitoring, which no launch without a schedule may state.
- **A run stored before runs recorded a mode** is taken up as ``apparatus``, what a launch stating nothing is.
- **A launch whose runs disagree** is refused, naming each run's mode, before anything is started.

Mutations that turn this file red: either ``LaunchGroup`` of ``run/resume.py`` built without the stored mode;
``admit_resumed_run`` not passing the run's mode, or passing it without its schedule.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.kernel import ValidationFailedError
from threetears.evals.ops import LaunchArguments, OpsHost, job_resume, run_job_id, run_launch
from threetears.evals.run import ArmPlan, EvalLaunch, LaunchRequest
from threetears.evals.schema.models import ScheduleStamp, SpendMode
from packages.evals.tests.fixtures.toyhost.host import with_kinds
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.lease_support import ClockedStore, HeldGate, held_extraction, other_process, until
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import TOYHOST_SCOPE, TOYHOST_SUBJECT, ops_fixture, settled

#: What a kind reads of the launch it plans an arm for: its mode, and the schedule that launched it.
type _Read = tuple[SpendMode, ScheduleStamp | None]

_STAMP = ScheduleStamp(schedule_id="schedule:nightly", version=3)


async def _shut_down(
    monkeypatch: pytest.MonkeyPatch, *, spend_mode: SpendMode, schedule: ScheduleStamp | None, models: list[str]
) -> tuple[OpsHost, ClockedStore, HeldGate, str, list[str]]:
    """A launch shut down with a cell in flight: a process over its store, the store, the gate its cells wait on, its
    job's id and its runs'."""
    gate = held_extraction(monkeypatch, passing=1)
    store = ClockedStore()
    host = off_loop(ops_fixture, store=store).host
    arguments = LaunchArguments(
        template_id=toyhost_template().id, subject_id=TOYHOST_SUBJECT.subject_id, models=models, spend_mode=spend_mode
    )
    (job,) = (await run_launch(host, arguments, TOYHOST_SCOPE, schedule=schedule)).jobs

    def run_ids() -> list[str]:
        launch, _ = off_loop(
            host.eval_host.storage.load_job_record, EvalLaunch, job.job_id.removeprefix("launch:"), TOYHOST_SCOPE
        )
        assert launch is not None
        return launch.run_ids

    await until(lambda: len(run_ids()) == len(models) and gate.held >= 1)
    await host.launch.job_manager.shutdown()
    return host, store, gate, job.job_id, run_ids()


def _reading(host: OpsHost) -> tuple[OpsHost, list[_Read]]:
    """Another process over ``host``'s store, and what its kind reads of each arm's launch as it plans the arm."""
    read: list[_Read] = []
    (launchable,) = host.launch.kinds.values()
    own_plan = launchable.plan_arm
    assert own_plan is not None

    def plan(request: LaunchRequest) -> ArmPlan:
        read.append((request.launch_group.spend_mode, request.launch_group.schedule))
        return own_plan(request)

    other = other_process(host)
    kinds = {TOY_EXTRACTOR_KIND: replace(launchable, plan_arm=plan)}
    return replace(other, launch=with_kinds(other.launch, kinds)), read


def _stored(store: ClockedStore, run_id: str) -> dict[str, Any]:
    document = store.get(run_id, TOYHOST_SCOPE)
    assert document is not None
    return document


@pytest.mark.parametrize(("spend_mode", "schedule"), [("decision", None), ("monitoring", _STAMP)])
async def test_a_run_taken_up_again_is_planned_under_the_mode_and_schedule_it_was_launched_under(
    monkeypatch: pytest.MonkeyPatch, spend_mode: SpendMode, schedule: ScheduleStamp | None
) -> None:
    host, store, gate, _job_id, (run_id,) = await _shut_down(
        monkeypatch, spend_mode=spend_mode, schedule=schedule, models=[RUN_MODELS[0]]
    )
    resumer, read = _reading(host)
    gate.set()

    await job_resume(resumer, run_job_id(run_id), TOYHOST_SCOPE)

    assert (await settled(resumer, run_job_id(run_id))).state == "completed"
    assert set(read) == {(spend_mode, schedule)}
    assert _stored(store, run_id)["spend_mode"] == spend_mode


@pytest.mark.parametrize(("spend_mode", "schedule"), [("decision", None), ("monitoring", _STAMP)])
async def test_a_launch_taken_up_again_plans_every_arm_under_the_mode_and_schedule_it_was_launched_under(
    monkeypatch: pytest.MonkeyPatch, spend_mode: SpendMode, schedule: ScheduleStamp | None
) -> None:
    host, _store, gate, job_id, run_ids = await _shut_down(
        monkeypatch, spend_mode=spend_mode, schedule=schedule, models=list(RUN_MODELS)
    )
    resumer, read = _reading(host)
    gate.set()

    await job_resume(resumer, job_id, TOYHOST_SCOPE)

    assert (await settled(resumer, job_id)).state == "completed"
    assert read == [(spend_mode, schedule)] * (2 * len(run_ids)), "each arm as it is checked, and again as it starts"


async def test_a_run_stored_before_runs_recorded_a_mode_is_taken_up_as_apparatus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, store, gate, _job_id, (run_id,) = await _shut_down(
        monkeypatch, spend_mode="decision", schedule=None, models=[RUN_MODELS[0]]
    )
    document = _stored(store, run_id)
    del document["spend_mode"]
    store.upsert(document)
    resumer, read = _reading(host)
    gate.set()

    await job_resume(resumer, run_job_id(run_id), TOYHOST_SCOPE)

    assert (await settled(resumer, run_job_id(run_id))).state == "completed"
    assert set(read) == {("apparatus", None)}
    assert "spend_mode" not in _stored(store, run_id), "and it still records no mode: it never stated one"


async def test_a_launch_whose_runs_were_launched_under_different_modes_is_not_taken_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, store, _gate, job_id, (first, second) = await _shut_down(
        monkeypatch, spend_mode="decision", schedule=None, models=list(RUN_MODELS)
    )
    store.upsert(_stored(store, second) | {"spend_mode": "apparatus"})
    before = [_stored(store, run_id) for run_id in (first, second)]
    resumer, read = _reading(host)

    with pytest.raises(ValidationFailedError) as refused:
        await job_resume(resumer, job_id, TOYHOST_SCOPE)

    assert f"run '{first}' decision" in refused.value.message and f"run '{second}' apparatus" in refused.value.message
    assert "run:<run id>" in refused.value.remedy, "each run is still taken up on its own"
    assert read == [] and [_stored(store, run_id) for run_id in (first, second)] == before
