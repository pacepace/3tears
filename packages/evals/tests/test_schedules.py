"""Scheduled runs: a stored schedule, re-run unattended by a host's trigger calling one entry point, ``tick``.

Driven over the toy host's operations host and store, with the store's clock moved by hand between ticks, so a day
passes without a test waiting for one. Each test is one acceptance property of the schedule primitive: what a
scheduled run records, one run per day across a restart with a missed day recorded, one launch for two ticks at one
slot, no overlap, the monitoring figure and the day's cap refused at admission, a pause and the stop for a stuck
schedule, every
outcome reaching the host's sink (a raising one changing nothing), the spend mode on every launch and run, a hand run
as apparatus, and the regression check of a completed run with the boundary a moved judge puts across it.
"""

from __future__ import annotations

from dataclasses import replace

import asyncio
import logging
import threading
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from pydantic import ValidationError

from threetears.evals.analysis.contention import CONCURRENT, EXECUTION_MODE
from threetears.evals.kernel import EvalStorage, StorageError, UnreadableRunError, ValidationFailedError
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.metrics import MeasureFamily, MetricDescriptor
from threetears.evals.ops import (
    CaseSetMint,
    LaunchArguments,
    OpsHost,
    RegressionAlert,
    RegressionSink,
    ScheduleOutcome,
    ScheduleSink,
    ScheduleTicker,
    UnitsSpent,
    case_set_mint,
    run_launch,
    schedule_create,
    schedule_fires,
    schedule_pause,
    schedule_resume,
    schedule_run_now,
    schedule_update,
    schedules_list,
    spend_by_mode,
)
from threetears.evals.run import EvalLaunch, LaunchSettings
from threetears.evals.schema import (
    REPLICATE,
    LatencyMetrics,
    CaseSetRef,
    EvalRun,
    EvalSchedule,
    EvalScheduleFire,
    JobLease,
    RubricScore,
    ScheduleCadence,
    ScheduleDeclaration,
    ScheduleStamp,
    ScheduleWatch,
    MeasureThreshold,
    ScheduledLaunch,
)
from threetears.evals.schema.models import (
    TRANSCRIPT_DIM_ID,
    ClaimRegrade,
    ClaimRegradePrior,
    ClaimRescore,
    EvalResult,
    JudgeRescore,
    RoleUsage,
    RubricDim,
)
from threetears.evals.schema.schedule import FireState, schedule_doc_id
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import declared, make_eval_result, make_eval_run
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template, toyhost_test_cases
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import ops_fixture, settled

_ENV = "prod"
_TEMPLATE = toyhost_template()
_CASE_SET = "monitor"
_START = datetime(2026, 11, 29, 5, 0, tzinfo=UTC)

#: The host's monitoring figures, named as an operator of the toy host turns them.
_MONITORING = TOYHOST_LAUNCH_SETTINGS.model_copy(
    update={
        "monitoring_max_cost_usd": 1.0,
        "monitoring_day_cap_usd": 2.0,
        "monitoring_max_cases": 10,
        "monitoring_max_k_runs": 1,
        "monitoring_max_arms": 2,
        "setting_names": {
            **TOYHOST_LAUNCH_SETTINGS.setting_names,
            "monitoring_max_cost_usd": "toyhost.monitoring.max_cost",
            "monitoring_day_cap_usd": "toyhost.monitoring.day_cap",
        },
    }
)


class _Clock:
    """The store's clock, moved by the test."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class _Outcomes(ScheduleSink):
    """Keeps every outcome it is handed."""

    def __init__(self) -> None:
        self.outcomes: list[ScheduleOutcome] = []

    async def __call__(self, outcome: ScheduleOutcome) -> None:
        self.outcomes.append(outcome)

    def kinds(self) -> list[tuple[str, str | None]]:
        return [(outcome.outcome, outcome.slot) for outcome in self.outcomes]


class _BrokenOutcomes(ScheduleSink):
    """Raises on every outcome, and counts how often it was asked."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, outcome: ScheduleOutcome) -> None:
        self.calls += 1
        raise RuntimeError("the channel is down")


class _Alerts(RegressionSink):
    """Keeps every regression it is handed."""

    def __init__(self) -> None:
        self.alerts: list[RegressionAlert] = []

    async def __call__(self, alert: RegressionAlert) -> None:
        self.alerts.append(alert)


def _host(
    clock: _Clock,
    *,
    store: InMemoryDocumentStore | None = None,
    settings: LaunchSettings = _MONITORING,
    profile: HostProfile | None = None,
) -> OpsHost:
    """The toy operations host over ``store``, its clock the test's, its template's cases stored and frozen."""
    return off_loop(_built_host, clock, store, settings, profile)


def _built_host(
    clock: _Clock, store: InMemoryDocumentStore | None, settings: LaunchSettings, profile: HostProfile | None
) -> OpsHost:
    fixture = ops_fixture(generation=False, settings=settings, store=store, clock=clock, profile=profile)
    storage = fixture.host.eval_host.storage
    for case in toyhost_test_cases(_TEMPLATE):
        storage.save_test_case(case)
    if storage.load_case_set(_CASE_SET, 1, TOYHOST_SCOPE) is None:
        case_set_mint(
            fixture.host.eval_host,
            CaseSetMint(
                case_set=_CASE_SET,
                template_id=_TEMPLATE.id,
                test_case_ids=[case.id for case in toyhost_test_cases(_TEMPLATE)][:3],
            ),
            TOYHOST_SCOPE,
        )
    return fixture.host


def _declaration(
    name: str = "nightly",
    *,
    cadence: ScheduleCadence | None = None,
    max_cost_usd: float = 1.0,
    max_metered_calls: int | None = 10,
    suspend_after: int = 3,
    environment: str = _ENV,
) -> ScheduleDeclaration:
    return ScheduleDeclaration(
        name=name,
        launch=ScheduledLaunch(
            template_id=_TEMPLATE.id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            case_set_name=_CASE_SET,
            case_set_version=1,
            max_cost_usd=max_cost_usd,
            max_metered_calls=max_metered_calls,
        ),
        cadence=cadence or ScheduleCadence(kind="daily", at="06:00", time_zone="UTC"),
        environment=environment,
        suspend_after=suspend_after,
    )


def _ticker(host: OpsHost, outcomes: ScheduleSink | None = None, **kwargs: object) -> ScheduleTicker:
    return ScheduleTicker(host=host, environment=_ENV, scope_ids=[TOYHOST_SCOPE], outcomes=outcomes, **kwargs)  # type: ignore[arg-type]


def _fires(host: OpsHost, scope_id: str = TOYHOST_SCOPE) -> list[EvalScheduleFire]:
    return off_loop(host.eval_host.storage.query_schedule_fires, scope_id)


def _runs(host: OpsHost, scope_id: str = TOYHOST_SCOPE) -> list[EvalRun]:
    return [run for run in off_loop(host.eval_host.storage.query_eval_runs, scope_id) if run.schedule is not None]


async def _finish(host: OpsHost, scope_id: str = TOYHOST_SCOPE) -> None:
    """Wait for every launched slot's launch to end, so the clock may move without a live lease lapsing."""
    for fire in _fires(host, scope_id):
        if fire.state == "launched" and fire.launch_id is not None:
            await settled(host, f"launch:{fire.launch_id}", scope_id)


async def _tick(
    ticker: ScheduleTicker, clock: _Clock, at: datetime, *, deploy: str | None = None, finish: bool = True
) -> None:
    """Move the clock to ``at`` and tick; then, unless a slot's launch is another process's, wait for each launch."""
    clock.at = at
    await ticker.tick(deploy=deploy)
    if finish:
        await _finish(ticker.host)


async def test_a_scheduled_run_records_its_case_set_its_schedule_version_and_monitoring() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    schedule = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    ticker = _ticker(host)

    await _tick(ticker, clock, _START.replace(hour=6, minute=30))

    (run,) = _runs(host)
    (fire,) = _fires(host)
    assert run.case_set == CaseSetRef(name=_CASE_SET, version=1)
    assert run.schedule == ScheduleStamp(schedule_id=schedule.id, version=1, fire_id=fire.id)
    assert run.spend_mode == "monitoring"
    launch, _ = off_loop(host.eval_host.storage.load_job_record, EvalLaunch, cast(str, fire.launch_id), TOYHOST_SCOPE)
    assert launch is not None and (launch.spend_mode, launch.schedule) == ("monitoring", run.schedule)

    await schedule_update(host, _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, version=1)
    await _tick(ticker, clock, _START + timedelta(days=1, hours=1, minutes=30))

    versions = sorted(run.schedule.version for run in _runs(host) if run.schedule is not None)
    assert versions == [1, 2], "the run launched after the edit records the version it was launched at"


async def test_across_a_restart_one_run_is_launched_a_day_and_a_missed_day_is_recorded() -> None:
    clock = _Clock(_START)
    store = InMemoryDocumentStore()
    host = _host(clock, store=store)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()

    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=6, minute=30))
    # The process restarts: a new host and a new ticker over the same store tick the same day again.
    restarted = _host(clock, store=store)
    await _tick(_ticker(restarted, outcomes), clock, _START.replace(hour=9))
    assert len(_runs(restarted)) == 1, "a restart within the day launches nothing more"

    # No tick on the 30th; the next comes on 1 December.
    await _tick(_ticker(restarted, outcomes), clock, datetime(2026, 12, 1, 7, 0, tzinfo=UTC))

    slots = {fire.slot: fire.outcome for fire in _fires(restarted)}
    assert slots == {"daily:2026-11-29": "completed", "daily:2026-11-30": "missed", "daily:2026-12-01": None}
    assert len(_runs(restarted)) == 2, "none twice, and no catch-up launch for the missed day"
    assert outcomes.kinds() == [("missed", "daily:2026-11-30")]


async def test_after_its_slot_records_are_reset_a_schedule_records_no_backlog_of_misses_and_says_so_once() -> None:
    month_ago = _START - timedelta(days=30)
    clock = _Clock(month_ago)
    store = InMemoryDocumentStore()
    host = _host(clock, store=store)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    await _tick(_ticker(host), clock, month_ago.replace(hour=6, minute=30))
    assert len(_fires(host)) == 1

    off_loop(host.eval_host.storage.reset_core, [TOYHOST_SCOPE])
    reset = _host(clock, store=store)
    assert _fires(reset) == [], "the core reset took every slot record; the schedule, durable, stands"
    outcomes = _Outcomes()
    ticker = _ticker(reset, outcomes)
    await _tick(ticker, clock, _START.replace(hour=6, minute=30))
    await _tick(ticker, clock, _START.replace(hour=9))

    assert [fire.slot for fire in _fires(reset)] == ["daily:2026-11-29"], "no day before today is recorded missed"
    assert outcomes.kinds() == [("records_reset", None)], "one outcome says the records are gone, not one a day"
    assert "30 days from 2026-10-30 to 2026-11-28" in outcomes.outcomes[0].reason

    await _tick(ticker, clock, datetime(2026, 12, 1, 7, 0, tzinfo=UTC))
    assert {fire.slot: fire.outcome for fire in _fires(reset)}["daily:2026-11-30"] == "missed", (
        "a day after a stored slot is a miss the store shows"
    )


class _BothReadTheSlot(InMemoryDocumentStore):
    """Holds the first two reads of a slot's record until both have been made: two ticks that each found the slot
    undecided, so each goes on to claim it, as two processes ticking at once do."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0
        self.counting = threading.Lock()
        self.both = threading.Barrier(2, timeout=10)

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        read = super().get_with_etag(doc_id, scope_id)
        if ":daily:" in doc_id:
            with self.counting:
                self.reads += 1
                held = self.reads <= 2
            if held:
                self.both.wait()
        return read


async def test_two_ticks_at_one_slot_launch_once() -> None:
    clock = _Clock(_START)
    store = _BothReadTheSlot()
    first, second = _host(clock, store=store), _host(clock, store=store)
    await schedule_create(first, _declaration(), TOYHOST_SCOPE, created_by="ops")
    clock.at = _START.replace(hour=6, minute=1)

    await asyncio.gather(_ticker(first).tick(), _ticker(second).tick())
    await _finish(first)

    (fire,) = _fires(first)
    assert fire.state == "launched"
    assert len(_runs(first)) == 1, "both found the slot undecided; one claim landed, and only it launched"


def _running_launch(
    host: OpsHost, schedule: EvalSchedule, slot: str, *, cap: float, state: FireState = "launched"
) -> None:
    """A slot another process launched whose run is still running under its live lease, at its full cap; ``claimed``
    is one whose launch started but whose ``launched`` write never landed."""
    storage = host.eval_host.storage
    lease = JobLease(holder="other-process", expires_at=(_START + timedelta(days=30)).isoformat())
    launch = EvalLaunch(
        id="launch-elsewhere",
        scope_id=TOYHOST_SCOPE,
        template_id=_TEMPLATE.id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        models=[RUN_MODELS[0]],
        k_runs=1,
        n_variations=0,
        run_ids=["run-elsewhere"],
        lease=lease,
        spend_mode="monitoring",
    )
    storage.save_job_record(launch.to_dict(), if_match=None, create_only=True)
    run = make_eval_run(
        id="run-elsewhere",
        scope_id=TOYHOST_SCOPE,
        status="running",
        lease=lease,
        launch_group_id=launch.id,
        max_cost_usd=cap,
        spend_mode="monitoring",
        schedule=ScheduleStamp(schedule_id=schedule.id, version=1),
    )
    storage.save_eval_run(run)
    fire = EvalScheduleFire(
        id=f"{schedule.id}:{slot}",
        scope_id=TOYHOST_SCOPE,
        schedule_id=schedule.id,
        schedule_version=1,
        slot=slot,
        due_at=_START.isoformat(),
        decided_at=_START.isoformat(),
        day=_START.date().isoformat(),
        state=state,
        launch_id=launch.id,
        reserved_usd=cap,
    )
    storage.save_schedule_fire(fire, create_only=True)


async def test_a_tick_while_the_previous_run_is_unfinished_launches_nothing_and_says_skipped() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    schedule = await schedule_create(
        host, _declaration(cadence=ScheduleCadence(kind="deploy")), TOYHOST_SCOPE, created_by="ops"
    )
    off_loop(_running_launch, host, schedule, "deploy:build-1", cap=1.0)
    outcomes = _Outcomes()

    await _tick(_ticker(host, outcomes), clock, _START + timedelta(minutes=5), deploy="build-2", finish=False)

    assert outcomes.kinds() == [("skipped", "deploy:build-2")]
    assert "still running" in outcomes.outcomes[0].reason
    assert [run.id for run in _runs(host)] == ["run-elsewhere"], "nothing launched beside the unfinished run"


async def test_a_schedule_stating_no_metered_call_ceiling_is_refused_on_a_host_with_metered_tools() -> None:
    clock = _Clock(_START)
    host = _host(clock)

    with pytest.raises(ValidationFailedError, match="states no max_metered_calls") as refused:
        await schedule_create(host, _declaration(max_metered_calls=None), TOYHOST_SCOPE, created_by="ops")
    assert "launch.max_metered_calls" in refused.value.remedy
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    with pytest.raises(ValidationFailedError, match="states no max_metered_calls"):
        await schedule_update(host, _declaration(max_metered_calls=None), TOYHOST_SCOPE, version=1)

    unmetered = _host(clock, settings=_MONITORING.model_copy(update={"max_metered_calls": None}))
    declared = await schedule_create(
        unmetered, _declaration("unmetered", max_metered_calls=None), TOYHOST_SCOPE, created_by="ops"
    )
    assert declared.declaration.launch.max_metered_calls is None, "a host with no metered tools takes none"


async def test_a_launch_above_the_monitoring_cost_figure_is_refused_naming_the_setting() -> None:
    clock = _Clock(_START)
    store = InMemoryDocumentStore()
    await schedule_create(_host(clock, store=store), _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, created_by="ops")
    stricter = _host(clock, store=store, settings=_MONITORING.model_copy(update={"monitoring_max_cost_usd": 0.5}))
    outcomes = _Outcomes()

    await _tick(_ticker(stricter, outcomes), clock, _START.replace(hour=6, minute=30))

    (fire,) = _fires(stricter)
    assert (fire.outcome, fire.launch_id) == ("refused", None)
    assert fire.reason is not None and "toyhost.monitoring.max_cost" in fire.reason
    assert outcomes.kinds() == [("refused", "daily:2026-11-29")]
    assert _runs(stricter) == [], "nothing was spent"


async def test_a_launch_past_the_day_s_remainder_counting_unfinished_runs_at_their_full_cap_is_refused() -> None:
    clock = _Clock(_START)
    host = _host(clock, settings=_MONITORING.model_copy(update={"monitoring_day_cap_usd": 1.5}))
    elsewhere = await schedule_create(
        host, _declaration("on-deploy", cadence=ScheduleCadence(kind="deploy")), TOYHOST_SCOPE, created_by="ops"
    )
    off_loop(_running_launch, host, elsewhere, "deploy:build-1", cap=1.0)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()

    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=6, minute=30), finish=False)

    nightly = next(fire for fire in _fires(host) if fire.slot == "daily:2026-11-29")
    assert nightly.outcome == "refused"
    assert nightly.reason is not None and "toyhost.monitoring.day_cap" in nightly.reason
    assert "$2.0000" in nightly.reason, "the unfinished run at its full $1 cap and this launch's $1"
    assert [run.id for run in _runs(host)] == ["run-elsewhere"], "nothing was spent"


async def test_after_n_outcomes_in_a_row_other_than_completed_the_schedule_suspends_once() -> None:
    clock = _Clock(_START)
    store = InMemoryDocumentStore()
    await schedule_create(_host(clock, store=store), _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, created_by="ops")
    refusing = _host(clock, store=store, settings=_MONITORING.model_copy(update={"monitoring_max_cost_usd": 0.5}))
    outcomes = _Outcomes()
    ticker = _ticker(refusing, outcomes)

    for day in range(4):
        await _tick(ticker, clock, _START + timedelta(days=day, hours=2))

    assert [kind for kind, _slot in outcomes.kinds()] == ["refused", "refused", "refused", "suspended"]
    assert [fire.slot for fire in _fires(refusing)] == [
        "daily:2026-12-01",
        "daily:2026-11-30",
        "daily:2026-11-29",
    ], "the fourth day's tick launched and decided nothing"
    stored, _ = off_loop(refusing.eval_host.storage.load_schedule_with_etag, schedule_doc_id("nightly"), TOYHOST_SCOPE)
    assert stored is not None and stored.suspended is not None

    healthy = _host(clock, store=store)
    await schedule_resume(healthy, "nightly", TOYHOST_SCOPE)
    await _tick(_ticker(healthy, outcomes), clock, _START + timedelta(days=4, hours=2))
    assert len(_runs(healthy)) == 1, "resumed, it launches again"
    assert [kind for kind, _slot in outcomes.kinds()].count("suspended") == 1, "the suspension was delivered once"


async def test_a_paused_schedule_launches_nothing_and_misses_no_day_and_resumes_from_now() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()
    ticker = _ticker(host, outcomes)

    paused = await schedule_pause(host, "nightly", TOYHOST_SCOPE)
    for day in range(2):
        await _tick(ticker, clock, _START + timedelta(days=day, hours=2))

    assert paused.paused and paused.version == 1, "a pause edits no declaration, so the version it was at stands"
    assert (_fires(host), _runs(host), outcomes.kinds()) == ([], [], []), "two due days: no launch and no miss"

    await schedule_resume(host, "nightly", TOYHOST_SCOPE)
    await _tick(ticker, clock, _START + timedelta(days=2, hours=2))

    assert [fire.slot for fire in _fires(host)] == ["daily:2026-12-01"], "resumed from now, with no backlog of days"
    assert len(_runs(host)) == 1 and outcomes.kinds() == []
    edited = await schedule_update(host, _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, version=paused.version)
    assert edited.version == 2


class _PausedOnRead(InMemoryDocumentStore):
    """Once ``pausing`` is set, every read of a schedule finds it paused: an operator who paused it after the tick
    read the scope's schedules, and before the tick read it again to write a suspension."""

    pausing = False

    def get_with_etag(self, doc_id: str, scope_id: str) -> tuple[dict[str, Any] | None, str | None]:
        read, etag = super().get_with_etag(doc_id, scope_id)
        if self.pausing and read is not None and doc_id == schedule_doc_id("nightly"):
            return {**read, "paused": True}, etag
        return read, etag


async def test_a_schedule_paused_while_its_tick_would_suspend_it_is_not_suspended() -> None:
    clock = _Clock(_START)
    store = _PausedOnRead()
    await schedule_create(_host(clock, store=store), _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, created_by="ops")
    refusing = _host(clock, store=store, settings=_MONITORING.model_copy(update={"monitoring_max_cost_usd": 0.5}))
    outcomes = _Outcomes()
    ticker = _ticker(refusing, outcomes)
    for day in range(2):
        await _tick(ticker, clock, _START + timedelta(days=day, hours=2))

    # The third refusal is decided on this tick, which then reads the schedule to suspend it, and finds it paused.
    store.pausing = True
    await _tick(ticker, clock, _START + timedelta(days=2, hours=2))
    store.pausing = False

    stored, _ = off_loop(refusing.eval_host.storage.load_schedule_with_etag, schedule_doc_id("nightly"), TOYHOST_SCOPE)
    assert stored is not None and stored.suspended is None
    assert [kind for kind, _slot in outcomes.kinds()] == ["refused", "refused", "refused"]


async def test_every_outcome_other_than_completed_reaches_the_port_with_its_run() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()
    ticker = _ticker(host, outcomes)
    await _tick(ticker, clock, _START.replace(hour=6, minute=30))
    (run,) = _runs(host)
    # The run ended failed (as a provider's outage ends one), before the next tick reads it.
    assert off_loop(host.eval_host.storage.merge_job_record_fields, run.id, TOYHOST_SCOPE, {"status": "failed"})
    assert outcomes.outcomes == [], "the launch has not been settled yet"

    await _tick(ticker, clock, _START.replace(hour=7))

    (outcome,) = outcomes.outcomes
    assert (outcome.outcome, outcome.run_ids) == ("failed", [run.id])
    (fire,) = _fires(host)
    assert (fire.state, fire.outcome, fire.reported) == ("settled", "failed", True)


async def test_a_slot_claimed_by_a_process_that_stopped_is_settled_lost() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    schedule = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    claimed = EvalScheduleFire(
        id=f"{schedule.id}:daily:2026-11-29",
        scope_id=TOYHOST_SCOPE,
        schedule_id=schedule.id,
        schedule_version=1,
        slot="daily:2026-11-29",
        due_at=_START.replace(hour=6).isoformat(),
        decided_at=_START.replace(hour=6).isoformat(),
        day="2026-11-29",
        state="claimed",
        reserved_usd=1.0,
    )
    off_loop(host.eval_host.storage.save_schedule_fire, claimed, create_only=True)
    outcomes = _Outcomes()

    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=6, minute=5))
    assert outcomes.outcomes == [], "a fresh claim may still be launching"
    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=7))

    assert outcomes.kinds() == [("lost", "daily:2026-11-29")]


class _OneScopeUnread(InMemoryDocumentStore):
    """Fails every read of one scope's schedules, as a store whose partition for it is down."""

    def by_doc_type(
        self,
        doc_type: str,
        scope_id: str,
        *,
        order_by: str | None = None,
        descending: bool = True,
        limit: int | None = None,
        after: tuple[Any, str] | None = None,
        exclude: Sequence[str] = (),
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        if doc_type == "eval_schedule" and scope_id == "unreadable-scope":
            raise StorageError("the partition holding this scope did not answer")
        return super().by_doc_type(
            doc_type,
            scope_id,
            order_by=order_by,
            descending=descending,
            limit=limit,
            after=after,
            exclude=exclude,
            field_in=field_in,
            **field_eq,
        )


async def test_a_scope_whose_schedules_cannot_be_read_is_reported_and_the_other_scopes_still_tick() -> None:
    clock = _Clock(_START)
    host = _host(clock, store=_OneScopeUnread())
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()
    ticker = ScheduleTicker(
        host=host, environment=_ENV, scope_ids=["unreadable-scope", TOYHOST_SCOPE], outcomes=outcomes
    )
    clock.at = _START.replace(hour=6, minute=30)

    tick = await ticker.tick()
    await _finish(host)

    assert tick.unread == ["unreadable-scope"]
    (unread,) = outcomes.outcomes
    assert (unread.outcome, unread.scope_id, unread.schedule_id) == ("unread", "unreadable-scope", None)
    assert "did not answer" in unread.reason
    assert [fire.slot for fire in tick.decided] == ["daily:2026-11-29"], "the readable scope was still ticked"
    assert len(_runs(host)) == 1


class _LaunchedWriteFails(InMemoryDocumentStore):
    """Fails the first write that moves a slot to ``launched``: the launch has started, and its record of it is lost."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        if document.get("doc_type") == "eval_schedule_fire" and document.get("state") == "launched" and not self.failed:
            self.failed = True
            raise StorageError("the store dropped the write")
        super().upsert(document, if_match=if_match, create_only=create_only)


async def test_a_launch_whose_launched_write_failed_is_settled_from_its_runs_never_as_lost() -> None:
    clock = _Clock(_START)
    store = _LaunchedWriteFails()
    host = _host(clock, store=store)
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()
    ticker = _ticker(host, outcomes)

    await _tick(ticker, clock, _START.replace(hour=6, minute=30), finish=False)
    assert store.failed, "the launch started and the write recording it failed"
    (claimed,) = _fires(host)
    assert claimed.state == "claimed" and claimed.launch_id is not None, "the claim recorded the launch's id first"
    await settled(host, f"launch:{claimed.launch_id}")
    (run,) = _runs(host)

    await _tick(ticker, clock, _START.replace(hour=6, minute=45))

    (fire,) = _fires(host)
    assert (fire.state, fire.outcome, fire.run_ids) == ("settled", "completed", [run.id])
    assert outcomes.outcomes == [], "a launch that completed is no outcome to hand on, and never a loss"


async def test_a_claimed_slot_whose_launch_is_still_running_holds_the_day_cap_and_is_moved_to_launched() -> None:
    clock = _Clock(_START)
    host = _host(clock, settings=_MONITORING.model_copy(update={"monitoring_day_cap_usd": 1.5}))
    elsewhere = await schedule_create(
        host, _declaration("on-deploy", cadence=ScheduleCadence(kind="deploy")), TOYHOST_SCOPE, created_by="ops"
    )
    off_loop(_running_launch, host, elsewhere, "deploy:build-1", cap=1.0, state="claimed")
    await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    outcomes = _Outcomes()

    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=6, minute=30), finish=False)

    fires = {fire.slot: fire for fire in _fires(host)}
    assert fires["deploy:build-1"].state == "launched", "its started launch is recorded on it, not settled lost"
    assert fires["daily:2026-11-29"].outcome == "refused", "its running run held the day cap at its full $1"
    assert ("lost", "deploy:build-1") not in outcomes.kinds()


async def test_a_sink_that_raises_changes_no_record_and_stops_no_later_outcome() -> None:
    clock = _Clock(_START)
    store = InMemoryDocumentStore()
    await schedule_create(_host(clock, store=store), _declaration(max_cost_usd=0.9), TOYHOST_SCOPE, created_by="ops")
    refusing = _host(clock, store=store, settings=_MONITORING.model_copy(update={"monitoring_max_cost_usd": 0.5}))
    broken = _BrokenOutcomes()
    ticker = _ticker(refusing, broken)

    await _tick(ticker, clock, _START.replace(hour=6, minute=30))
    await _tick(ticker, clock, _START + timedelta(days=2, hours=2))

    assert broken.calls == 3, "the refusal, then the missed day and the next refusal, each offered"
    assert {fire.slot: fire.outcome for fire in _fires(refusing)} == {
        "daily:2026-11-29": "refused",
        "daily:2026-11-30": "missed",
        "daily:2026-12-01": "refused",
    }


async def test_a_hand_launch_stating_monitoring_is_refused_and_every_launch_records_its_mode() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    arguments = LaunchArguments(
        template_id=_TEMPLATE.id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        models=[RUN_MODELS[0]],
        k_runs=1,
        case_set_name=_CASE_SET,
        case_set_version=1,
    )

    with pytest.raises(ValidationFailedError, match="only a schedule's tick launches"):
        await run_launch(host, arguments.model_copy(update={"spend_mode": "monitoring"}), TOYHOST_SCOPE)
    for launch in (arguments.model_copy(update={"spend_mode": "decision"}), arguments):
        started = await run_launch(host, launch, TOYHOST_SCOPE)
        await settled(host, started.jobs[0].job_id)

    stored = off_loop(host.eval_host.storage.query_eval_runs, TOYHOST_SCOPE)
    assert sorted(run.spend_mode for run in stored if run.spend_mode is not None) == ["apparatus", "decision"], (
        "a launch stating decision, and one stating nothing, which is apparatus"
    )

    spend = await spend_by_mode(host, TOYHOST_SCOPE)
    assert set(spend.usd) == {"apparatus", "decision", "monitoring", "not_stated"}
    assert spend.runs["decision"] == 1 and spend.runs["monitoring"] == 0
    assert spend.runs["not_stated"] >= 1, "the corpus's runs were stored before the mode was recorded"


async def test_a_spend_read_counts_a_run_s_spend_as_its_cost_cap_counts_it() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    storage = host.eval_host.storage
    run = make_eval_run(id="run-counted", scope_id=TOYHOST_SCOPE, status="completed", spend_mode="monitoring")
    off_loop(storage.save_eval_run, run)
    rows = [
        make_eval_result(
            eval_run_id=run.id, scope_id=TOYHOST_SCOPE, test_case_id="tc-1", cost_usd=0.2, superseded_spend_usd=0.1
        ),
        # Written over an attempt nobody priced: the cap counts that attempt unpriced, so the spend read does too.
        make_eval_result(
            eval_run_id=run.id, scope_id=TOYHOST_SCOPE, test_case_id="tc-2", cost_usd=0.1, superseded_spend_usd=None
        ),
    ]
    for row in rows:
        off_loop(storage.save_eval_result, row)

    spend = await spend_by_mode(host, TOYHOST_SCOPE)

    assert spend.runs["monitoring"] == 1
    assert spend.usd["monitoring"] == pytest.approx(0.4)
    assert spend.unpriced == 1, "the attempt written over with no price is unpriced, as the run's cost cap counts it"


async def test_a_spend_read_totals_each_provider_s_units_by_mode_and_keeps_units_unknown_apart() -> None:
    host = _host(_Clock(_START))
    storage = host.eval_host.storage
    run = make_eval_run(id="run-units", scope_id=TOYHOST_SCOPE, status="completed", spend_mode="apparatus")
    off_loop(storage.save_eval_run, run)
    searched = RoleUsage(role="judge", provider="port", provider_unit="query", provider_units=3, call_count=4)
    unmetered = RoleUsage(role="external", provider="searxng", provider_unit="searches", call_count=5)
    rows = [
        make_eval_result(
            eval_run_id=run.id,
            scope_id=TOYHOST_SCOPE,
            test_case_id="tc-1",
            usage=[
                searched,
                RoleUsage(role="judge", model="judge-model", call_count=6),
                RoleUsage(
                    role="external", provider="searxng", provider_unit="searches", provider_units=2, call_count=2
                ),
                unmetered,
                RoleUsage(role="external", provider="searxng", provider_unit="searches"),
                # Only unanswered calls: no answer, skipped as the run summary skips it.
                RoleUsage(role="external", provider="searxng", provider_unit="searches", unanswered_lost=2),
            ],
            judge_rescores=[
                JudgeRescore(
                    dims=["conversation.tone"],
                    prior_judge_error="the judge's reply did not parse as the scoring schema",
                    scores={"conversation.tone": 4},
                    judge_model="judge-model",
                    usage=[searched.model_copy(update={"provider_units": 1, "call_count": 1})],
                    cost_usd=0.0,
                )
            ],
        ),
        # Written over a cut attempt, whose units no row keeps; re-judged, and the re-judge's search is counted.
        make_eval_result(
            eval_run_id=run.id,
            scope_id=TOYHOST_SCOPE,
            test_case_id="tc-2",
            written_over="cut",
            usage=[],
            claim_rescores=[
                ClaimRescore(
                    criteria=["enriched.claims"],
                    prior={"enriched.claims": "cost_cap"},
                    judge_model="judge-model",
                    usage=[searched.model_copy(update={"provider_units": 1, "call_count": 1})],
                    cost_usd=0.0,
                )
            ],
            claim_regrades=[
                ClaimRegrade(
                    criteria=["enriched.claims"],
                    prior={"enriched.claims": ClaimRegradePrior(fingerprint=None, loss="cost_cap")},
                    fingerprints={"enriched.claims": "e" * 64},
                    judge_model="judge-model",
                    usage=[searched.model_copy(update={"provider_units": 2, "call_count": 3})],
                    cost_usd=0.0,
                )
            ],
        ),
    ]
    for row in rows:
        off_loop(storage.save_eval_result, row)

    spend = await spend_by_mode(host, TOYHOST_SCOPE)

    assert set(spend.units) == {"apparatus", "decision", "monitoring", "not_stated"} and not spend.units["decision"]
    assert spend.units["apparatus"] == [
        UnitsSpent(
            role="external",
            provider="searxng",
            provider_unit="searches",
            units=2,
            calls=2,
            calls_units_unknown=5,
            rows_uncounted=1,
        ),
        UnitsSpent(role="judge", provider="port", provider_unit="query", units=7, calls=9),
    ], (
        "a token-metered row names no unit and is not counted; a row of no count of its unit is never read as none; "
        "a cell's re-judges and re-grades count beside it"
    )
    assert spend.attempts_units_unknown == 1


#: The window a bounded spend read counts from, a run created exactly at it, and the end of the history before it.
_SINCE = datetime(2026, 11, 1, tzinfo=UTC)


class _RunRowsRead(InMemoryDocumentStore):
    """The reference store, counting the run rows its typed reads return."""

    def __init__(self) -> None:
        super().__init__()
        self.run_rows = 0

    def by_doc_type(
        self,
        doc_type: str,
        scope_id: str,
        *,
        order_by: str | None = None,
        descending: bool = True,
        limit: int | None = None,
        after: tuple[Any, str] | None = None,
        exclude: Sequence[str] = (),
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        rows = super().by_doc_type(
            doc_type,
            scope_id,
            order_by=order_by,
            descending=descending,
            limit=limit,
            after=after,
            exclude=exclude,
            field_in=field_in,
            **field_eq,
        )
        self.run_rows += len(rows) if doc_type == "eval_run" else 0
        return rows


def _spent_at(storage: EvalStorage, run_id: str, created_at: datetime, usd: float, **fields: Any) -> None:
    """A run of one result, created at ``created_at``, that spent ``usd``."""
    storage.save_eval_run(
        make_eval_run(
            id=run_id,
            scope_id=TOYHOST_SCOPE,
            created_at=created_at.isoformat(),
            **{"status": "completed", "spend_mode": "decision", **fields},
        )
    )
    storage.save_eval_result(make_eval_result(eval_run_id=run_id, scope_id=TOYHOST_SCOPE, cost_usd=usd))


def _bounded_history(n_older: int) -> tuple[OpsHost, _RunRowsRead]:
    """A scope of ``n_older`` runs before :data:`_SINCE`, and three since: one at it, one archived, one later."""
    store = _RunRowsRead()
    host = ops_fixture(store=store).host
    storage = host.eval_host.storage
    for run in storage.query_eval_runs(TOYHOST_SCOPE):
        storage.delete_eval_run(run.id, TOYHOST_SCOPE)
    for index in range(n_older):
        _spent_at(storage, f"run-older-{index:04d}", _SINCE - timedelta(minutes=index + 1), 8.0)
    _spent_at(storage, "run-at-since", _SINCE, 0.25)
    _spent_at(storage, "run-archived", _SINCE + timedelta(days=1), 0.5, archived=True)
    _spent_at(storage, "run-later", _SINCE + timedelta(days=2), 1.0)
    store.run_rows = 0
    return host, store


async def test_a_spend_read_since_a_time_reads_the_window_s_runs_and_not_the_history_before_it() -> None:
    rows: dict[int, int] = {}
    for n_older in (150, 450):
        host, store = off_loop(_bounded_history, n_older)

        spend = await spend_by_mode(host, TOYHOST_SCOPE, since=_SINCE.isoformat())

        assert spend.runs["decision"] == 3 and spend.usd["decision"] == 1.75, "the run at the time, and an archived one"
        rows[n_older] = store.run_rows
    assert rows[150] == rows[450] < 150, "what it read grew with the runs before the window"


async def test_a_spend_read_since_a_time_counts_a_window_longer_than_a_page_whole() -> None:
    host, _store = off_loop(_bounded_history, 250)

    spend = await spend_by_mode(host, TOYHOST_SCOPE, since=(_SINCE - timedelta(minutes=240)).isoformat())

    assert spend.runs["decision"] == 243 and spend.usd["decision"] == 240 * 8.0 + 1.75


def _unreadable(store: InMemoryDocumentStore, run_id: str) -> None:
    """Make a stored run one this build's model refuses."""
    document = store.get(run_id, TOYHOST_SCOPE)
    assert document is not None
    store.upsert(document | {"k_runs": "several"})


async def test_a_spend_read_since_a_time_refuses_an_unreadable_run_in_the_window_and_leaves_one_before_it() -> None:
    host, store = off_loop(_bounded_history, 5)
    off_loop(_unreadable, store, "run-older-0001")

    spend = await spend_by_mode(host, TOYHOST_SCOPE, since=_SINCE.isoformat())
    assert spend.usd["decision"] == 1.75, "a run it does not count is no part of the total"

    off_loop(_unreadable, store, "run-at-since")
    with pytest.raises(UnreadableRunError) as refused:
        await spend_by_mode(host, TOYHOST_SCOPE, since=_SINCE.isoformat())
    assert refused.value.run_ids == ["run-at-since"]


async def test_running_a_schedule_now_is_an_apparatus_launch_of_its_stored_arguments() -> None:
    clock = _Clock(_START)
    host = _host(clock)
    schedule = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")

    started = await schedule_run_now(host, "nightly", TOYHOST_SCOPE)
    await settled(host, started.jobs[0].job_id)

    (run,) = _runs(host)
    assert run.spend_mode == "apparatus"
    assert run.schedule == ScheduleStamp(schedule_id=schedule.id, version=1)
    assert run.case_set == CaseSetRef(name=_CASE_SET, version=1)
    assert await schedule_fires(host, "nightly", TOYHOST_SCOPE) == [], "a hand run is no slot"


# --- the regression check of a completed scheduled run --------------------------------------------------------------

_WATCH_SCOPE = "uni-1"
_WATCH_CASES = [f"c{i}" for i in range(12)]


def _results(
    run: EvalRun,
    *,
    cost: float,
    transcript: int,
    ms: float = 1000.0,
    ms_per_case: float = 3.0,
    cost_per_case: float = 0.0001,
    concurrent: bool = False,
) -> list[EvalResult]:
    return [
        make_eval_result(
            covariates={EXECUTION_MODE: CONCURRENT} if concurrent else {},
            id=f"{run.id}-{case}",
            eval_run_id=run.id,
            scope_id=_WATCH_SCOPE,
            test_case_id=case,
            cost_usd=cost + index * cost_per_case,
            latency=LatencyMetrics(total_ms=ms + index * ms_per_case),
            transcript_score=RubricScore(
                dim=TRANSCRIPT_DIM_ID,
                score=transcript,
                scale="ordinal",
                served_model="judge-model",
                axis="capability",
                judge_temperature=0.0,
            ),
        )
        for index, case in enumerate(_WATCH_CASES)
    ]


def _completed_slots(
    storage: EvalStorage,
    schedule: EvalSchedule,
    *,
    later_judge: str,
    concurrent: bool = False,
    later_settings: dict[str, Any] | None = None,
) -> None:
    """A completed slot with its run, then a launched slot whose launch has just completed a costlier run, recorded
    with ``later_settings`` as its apparatus settings where given."""
    earlier = make_eval_run(
        id="run-a",
        scope_id=_WATCH_SCOPE,
        test_case_ids=_WATCH_CASES,
        status="completed",
        judge_model="judge-a",
        created_at="2026-11-28T06:00:00+00:00",
    )
    later = make_eval_run(
        id="run-b",
        scope_id=_WATCH_SCOPE,
        test_case_ids=_WATCH_CASES,
        status="completed",
        judge_model=later_judge,
        launch_group_id="launch-b",
        created_at="2026-11-29T06:00:00+00:00",
        **({"apparatus_settings": later_settings} if later_settings is not None else {}),
    )
    for run, cost in ((earlier, 0.01), (later, 0.05)):
        storage.save_eval_run(run)
        for result in _results(
            run,
            cost=cost,
            transcript=5 if run is earlier else 1,
            ms=1000.0 if run is earlier else 1400.0,
            ms_per_case=3.0 if run is earlier else 8.0,  # one move for every case is never called separated
            cost_per_case=0.0001 if run is earlier else 0.0003,
            concurrent=concurrent,
        ):
            storage.save_eval_result(result)
    base = dict(scope_id=_WATCH_SCOPE, schedule_id=schedule.id, schedule_version=1)
    storage.save_schedule_fire(
        EvalScheduleFire(
            id=f"{schedule.id}:daily:2026-11-28",
            slot="daily:2026-11-28",
            due_at="2026-11-28T06:00:00+00:00",
            decided_at="2026-11-28T06:00:00+00:00",
            day="2026-11-28",
            state="settled",
            outcome="completed",
            run_ids=["run-a"],
            settled_at="2026-11-28T07:00:00+00:00",
            **base,  # type: ignore[arg-type]
        )
    )
    storage.save_job_record(
        EvalLaunch(
            id="launch-b",
            scope_id=_WATCH_SCOPE,
            template_id="tpl-1",
            subject_id="s-1",
            models=["sonnet"],
            k_runs=1,
            n_variations=0,
            run_ids=["run-b"],
            outcome="completed",
            ended_at="2026-11-29T06:30:00+00:00",
        ).to_dict(),
        if_match=None,
        create_only=True,
    )
    storage.save_schedule_fire(
        EvalScheduleFire(
            id=f"{schedule.id}:daily:2026-11-29",
            slot="daily:2026-11-29",
            due_at="2026-11-29T06:00:00+00:00",
            decided_at="2026-11-29T06:00:00+00:00",
            day="2026-11-29",
            state="launched",
            launch_id="launch-b",
            **base,  # type: ignore[arg-type]
        )
    )


def _watched_schedule(
    storage: EvalStorage, measures: Sequence[str], thresholds: dict[str, MeasureThreshold]
) -> EvalSchedule:
    at = "2026-11-28T05:00:00+00:00"
    declaration = _declaration().model_copy(
        update={"watch": ScheduleWatch(measures=list(measures), min_absolute_change=0.01, thresholds=thresholds)}
    )
    schedule = EvalSchedule(
        id=schedule_doc_id(declaration.name),
        scope_id=_WATCH_SCOPE,
        version=1,
        declaration=declaration,
        active_since=at,
        created_by="ops",
        created_at=at,
        updated_at=at,
    )
    storage.save_schedule(schedule, create_only=True)
    return schedule


def _hand_run_between(storage: EvalStorage) -> None:
    """A hand launch of the same contestant between the schedule's two runs, as costly as the later one."""
    between = make_eval_run(
        id="run-by-hand",
        scope_id=_WATCH_SCOPE,
        test_case_ids=_WATCH_CASES,
        status="completed",
        judge_model="judge-a",
        created_at="2026-11-28T18:00:00+00:00",
    )
    storage.save_eval_run(between)
    for result in _results(between, cost=0.05, transcript=1):
        storage.save_eval_result(result)


async def _settle_watched(
    *,
    measures: Sequence[str],
    later_judge: str,
    hand_run_between: bool = False,
    thresholds: dict[str, MeasureThreshold] | None = None,
    store: InMemoryDocumentStore | None = None,
    concurrent: bool = False,
    later_settings: dict[str, Any] | None = None,
) -> tuple[_Alerts, _Outcomes]:
    clock = _Clock(_START.replace(hour=6, minute=40))
    host = _host(clock, store=store)
    storage = host.eval_host.storage
    schedule = off_loop(_watched_schedule, storage, measures, thresholds or {})
    off_loop(
        _completed_slots,
        storage,
        schedule,
        later_judge=later_judge,
        concurrent=concurrent,
        later_settings=later_settings,
    )
    if hand_run_between:
        off_loop(_hand_run_between, storage)
    alerts, outcomes = _Alerts(), _Outcomes()
    ticker = ScheduleTicker(
        host=host, environment=_ENV, scope_ids=[_WATCH_SCOPE], outcomes=outcomes, regressions=alerts
    )

    await ticker.tick()

    return alerts, outcomes


async def test_a_completed_scheduled_run_whose_watched_measure_regressed_raises_an_alert(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.INFO, logger="threetears.evals.ops.regressions"):
        alerts, outcomes = await _settle_watched(measures=("cost_usd", TRANSCRIPT_DIM_ID), later_judge="judge-a")

    assert [(alert.measure, alert.run_id, alert.previous_run_id) for alert in alerts.alerts] == [
        ("cost_usd", "run-b", "run-a")
    ], "the cost regressed and was raised; the transcript fell on an uncalibrated judge"
    (unwatched,) = outcomes.outcomes
    assert unwatched.outcome == "unwatched" and unwatched.run_ids == ["run-b"]
    assert [(item.measure, item.run_id) for item in unwatched.unchecked] == [(TRANSCRIPT_DIM_ID, "run-b")]
    assert "not calibrated" in unwatched.unchecked[0].reason and "judge_profiles_list" in unwatched.unchecked[0].reason
    assert "not calibrated" in caplog.text


async def test_a_judged_step_on_uncalibrated_judges_is_reported_unwatched_whether_or_not_it_moved() -> None:
    """The report says nothing of the move: an unmoved transcript on the same judges reads the same as a fallen one."""
    clock = _Clock(_START.replace(hour=6, minute=40))
    host = _host(clock)
    storage = host.eval_host.storage
    schedule = off_loop(_watched_schedule, storage, (TRANSCRIPT_DIM_ID,), {})
    off_loop(_completed_slots, storage, schedule, later_judge="judge-a")
    for result in off_loop(storage.query_eval_results, _WATCH_SCOPE):
        if result.eval_run_id == "run-b" and result.transcript_score is not None:
            unmoved = result.transcript_score.model_copy(update={"score": 5})
            off_loop(storage.save_eval_result, result.model_copy(update={"transcript_score": unmoved}))
    alerts, outcomes = _Alerts(), _Outcomes()
    ticker = ScheduleTicker(
        host=host, environment=_ENV, scope_ids=[_WATCH_SCOPE], outcomes=outcomes, regressions=alerts
    )

    await ticker.tick()

    assert alerts.alerts == []
    (unwatched,) = outcomes.outcomes
    assert [(item.measure, "not calibrated" in item.reason) for item in unwatched.unchecked] == [
        (TRANSCRIPT_DIM_ID, True)
    ]


class _FirstResultReadFails(InMemoryDocumentStore):
    """Fails the first narrowed read of results once armed, as a store that drops one read: the first watched group's."""

    armed = False

    def iter_narrowed(
        self,
        doc_type: str,
        scope_id: str,
        *,
        exclude: Sequence[str] = (),
        exclude_in_items: Mapping[str, Sequence[str]] = {},
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> Iterator[dict[str, Any]]:
        if doc_type == "eval_result" and self.armed:
            self.armed = False
            raise StorageError("the store dropped the read")
        return super().iter_narrowed(
            doc_type, scope_id, exclude=exclude, exclude_in_items=exclude_in_items, field_in=field_in, **field_eq
        )


async def test_a_watched_group_whose_check_fails_is_named_and_the_next_group_is_still_checked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cost at the watch's pair and latency at its own figures are two groups. The first group's read fails: latency is
    still checked and alerts, and the outcome names cost as not checked, with no promise of a retry."""
    store = _FirstResultReadFails()
    clock = _Clock(_START.replace(hour=6, minute=40))
    host = _host(clock, store=store)
    storage = host.eval_host.storage
    schedule = off_loop(
        _watched_schedule, storage, ("cost_usd",), {"total_ms": MeasureThreshold(min_absolute_change=1.0)}
    )
    off_loop(_completed_slots, storage, schedule, later_judge="judge-a")
    alerts, outcomes = _Alerts(), _Outcomes()
    ticker = ScheduleTicker(
        host=host, environment=_ENV, scope_ids=[_WATCH_SCOPE], outcomes=outcomes, regressions=alerts
    )
    store.armed = True

    with caplog.at_level(logging.ERROR, logger="threetears.evals.ops.schedules"):
        await ticker.tick()

    assert [alert.measure for alert in alerts.alerts] == ["total_ms"], "the second group is checked"
    (unwatched,) = outcomes.outcomes
    assert unwatched.outcome == "unwatched"
    assert [(item.measure, item.run_id) for item in unwatched.unchecked] == [("cost_usd", "run-b")]
    assert "the store dropped the read" in unwatched.unchecked[0].reason
    assert "measures=['cost_usd']" in caplog.text, "the ERROR names the group's measures"
    assert "next tick" not in caplog.text, "a settled slot is not checked again, so nothing promises it"


async def test_a_watched_group_the_host_no_longer_declares_is_named_and_the_next_group_is_still_checked() -> None:
    """A stored measure the host stopped declaring: its group's watch cannot be built, and cost is still checked."""
    alerts, outcomes = await _settle_watched(
        measures=("cost_usd",),
        thresholds={"no_longer_declared": MeasureThreshold(min_absolute_change=1.0)},
        later_judge="judge-a",
    )

    assert [alert.measure for alert in alerts.alerts] == ["cost_usd"]
    (unwatched,) = outcomes.outcomes
    assert [(item.measure, item.run_id) for item in unwatched.unchecked] == [("no_longer_declared", "run-b")]
    assert "could not be built" in unwatched.unchecked[0].reason


async def test_a_watched_measure_neither_run_carries_is_reported_unwatched() -> None:
    """``field_accuracy`` is a measure the host declares and neither run's results carry: on the schedule's step there
    is nothing to compare, and the outcome says so, while cost still alerts."""
    alerts, outcomes = await _settle_watched(measures=("cost_usd", "field_accuracy"), later_judge="judge-a")

    assert [alert.measure for alert in alerts.alerts] == ["cost_usd"]
    (unwatched,) = outcomes.outcomes
    assert [(item.measure, item.run_id) for item in unwatched.unchecked] == [("field_accuracy", "run-b")]
    assert "no step into this run was compared" in unwatched.unchecked[0].reason


class _TemplateUnreadable(InMemoryDocumentStore):
    """Fails every read of one template once armed, as a store whose partition holding it is down."""

    armed = False

    def get(self, doc_id: str, scope_id: str) -> dict[str, Any] | None:
        if self.armed and doc_id == _TEMPLATE.id:
            raise StorageError("the partition holding the template did not answer")
        return super().get(doc_id, scope_id)


async def test_a_template_that_cannot_be_read_costs_only_the_watched_dimensions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without the rubric a watched dimension cannot be checked and is named; cost, held to the same figures, is still
    checked and alerts, and nothing promises the settled slot a retry."""
    store = _TemplateUnreadable()
    dimension = "extraction.layout_fidelity"
    clock = _Clock(_START.replace(hour=6, minute=40))
    host = _host(clock, store=store)
    storage = host.eval_host.storage
    schedule = off_loop(_watched_schedule, storage, ("cost_usd", dimension), {})
    off_loop(_completed_slots, storage, schedule, later_judge="judge-a")
    alerts, outcomes = _Alerts(), _Outcomes()
    ticker = ScheduleTicker(
        host=host, environment=_ENV, scope_ids=[_WATCH_SCOPE], outcomes=outcomes, regressions=alerts
    )
    store.armed = True

    with caplog.at_level(logging.ERROR, logger="threetears.evals.ops.schedules"):
        await ticker.tick()

    assert [alert.measure for alert in alerts.alerts] == ["cost_usd"]
    (unwatched,) = outcomes.outcomes
    assert [item.measure for item in unwatched.unchecked] == [dimension]
    assert "could not read its template's rubric" in caplog.text
    assert "next tick" not in caplog.text


async def test_a_judge_graded_host_measure_is_refused_where_a_watch_is_written() -> None:
    judged = MeasureFamily(name="reviewer_judged", graded_by="judge", description="A judge's reading.")
    tidiness = MetricDescriptor.model_validate(
        {
            "name": "tidiness",
            "reader_name": "Tidiness",
            "data_type": "numeric",
            "family": judged.name,
            "transferability_class": "judge_mediated",
            "attribution_scope": "subsystem",
            "description": "How tidy a judge reads the output.",
            "higher_is_better": True,
        }
    )
    profile = toyhost_profile()
    measures = MeasureRegistry((*TOYHOST_MEASURES, tidiness), families=(*profile.measures.families, judged))
    host = _host(_Clock(_START), profile=replace(profile, measures=measures))
    watching = _declaration().model_copy(update={"watch": ScheduleWatch(measures=["cost_usd", "tidiness"])})

    with pytest.raises(ValidationFailedError, match="tidiness") as refused:
        await schedule_create(host, watching, TOYHOST_SCOPE, created_by="ops")
    assert "rubric dimension" in (refused.value.remedy or "")


async def test_a_latency_watch_on_runs_read_under_concurrency_says_it_compared_nothing() -> None:
    """Both runs' results are marked concurrent: their latency is withheld, so latency has no step to compare, and the
    outcome says so rather than staying silent. Cost, read the same way, still alerts."""
    alerts, outcomes = await _settle_watched(measures=("cost_usd", "total_ms"), later_judge="judge-a", concurrent=True)

    assert [alert.measure for alert in alerts.alerts] == ["cost_usd"]
    (unwatched,) = outcomes.outcomes
    assert [(item.measure, item.run_id) for item in unwatched.unchecked] == [("total_ms", "run-b")]
    assert "concurren" in unwatched.unchecked[0].reason and "measure_latency" in unwatched.unchecked[0].reason


async def test_a_latency_watch_without_measure_latency_is_warned_of_where_it_is_written(
    caplog: pytest.LogCaptureFixture,
) -> None:
    host = _host(_Clock(_START))
    latency = _declaration().model_copy(update={"watch": ScheduleWatch(measures=["total_ms"])})
    with caplog.at_level(logging.WARNING, logger="threetears.evals.ops.schedules"):
        stored = await schedule_create(host, latency, TOYHOST_SCOPE, created_by="ops")
    assert "without launch.measure_latency" in caplog.text
    caplog.clear()
    declared = latency.launch.model_copy(update={"measure_latency": True})
    with caplog.at_level(logging.WARNING, logger="threetears.evals.ops.schedules"):
        await schedule_update(
            host, latency.model_copy(update={"launch": declared}), TOYHOST_SCOPE, version=stored.version
        )
    assert "measure_latency" not in caplog.text


async def test_a_scheduled_run_is_compared_with_its_schedule_s_previous_run_never_a_hand_run_between() -> None:
    alerts, outcomes = await _settle_watched(measures=("cost_usd",), later_judge="judge-a", hand_run_between=True)

    assert [(alert.measure, alert.run_id, alert.previous_run_id) for alert in alerts.alerts] == [
        ("cost_usd", "run-b", "run-a")
    ], "the step is from the schedule's own previous run; the hand run between, as costly, is not its series"
    assert outcomes.outcomes == []


async def test_a_moved_judge_is_reported_as_a_boundary_and_no_regression_is_read_across_it() -> None:
    alerts, outcomes = await _settle_watched(measures=("cost_usd",), later_judge="judge-b")

    assert alerts.alerts == []
    (boundary,) = outcomes.outcomes
    assert boundary.outcome == "boundary" and boundary.run_ids == ["run-b"]
    assert "judge_model" in boundary.reason


async def test_a_run_recording_its_first_set_up_draws_no_boundary_from_one_stored_before_it_was_recorded() -> None:
    """Every launch now records ``replicate: 1``; the schedule's previous run, stored before, records none. Both are
    the arm's first set-up, so no boundary is drawn and the regression is still watched across them."""
    alerts, outcomes = await _settle_watched(
        measures=("cost_usd",), later_judge="judge-a", later_settings={REPLICATE: 1}
    )

    assert [outcome.outcome for outcome in outcomes.outcomes] == []
    assert [(alert.measure, alert.run_id, alert.previous_run_id) for alert in alerts.alerts] == [
        ("cost_usd", "run-b", "run-a")
    ]


async def test_a_moved_host_setting_still_draws_a_boundary() -> None:
    """The replicate at 1 is the only setting left out: a host's own setting moved is a boundary as before."""
    alerts, outcomes = await _settle_watched(
        measures=("cost_usd",), later_judge="judge-a", later_settings={REPLICATE: 1, "grader_version": "v2"}
    )

    assert alerts.alerts == []
    (boundary,) = outcomes.outcomes
    assert boundary.outcome == "boundary" and "apparatus_settings" in boundary.reason


def test_a_declaration_names_a_valid_cadence() -> None:
    with pytest.raises(ValueError, match="HH:MM"):
        ScheduleCadence(kind="daily", at="6am")
    with pytest.raises(ValueError, match="IANA zone"):
        ScheduleCadence(kind="daily", at="06:00", time_zone="Mars/Olympus")
    with pytest.raises(ValueError, match="names no time"):
        ScheduleCadence(kind="deploy", at="06:00")


async def test_a_daily_cadence_is_due_at_its_local_time() -> None:
    clock = _Clock(datetime(2026, 11, 29, 12, 0, tzinfo=UTC))
    host = _host(clock)
    pacific = ScheduleCadence(kind="daily", at="06:00", time_zone="America/Los_Angeles")
    await schedule_create(host, _declaration(cadence=pacific), TOYHOST_SCOPE, created_by="ops")
    ticker = _ticker(host)

    await _tick(ticker, clock, datetime(2026, 11, 29, 13, 59, tzinfo=UTC))
    assert _fires(host) == [], "06:00 in Los Angeles is 14:00 UTC"
    await _tick(ticker, clock, datetime(2026, 11, 29, 14, 1, tzinfo=UTC))

    assert [fire.slot for fire in _fires(host)] == ["daily:2026-11-29"]


async def test_each_watched_measure_is_checked_at_its_own_thresholds() -> None:
    """Cost moved 0.04 and latency 400 ms or more on every case, both past the watch's 0.01; each with figures of its
    own is held to those."""
    alerts, _ = await _settle_watched(
        measures=("cost_usd",),
        thresholds={"total_ms": MeasureThreshold(min_absolute_change=1000.0)},
        later_judge="judge-a",
    )
    assert [alert.measure for alert in alerts.alerts] == ["cost_usd"], "latency moved less than its own 1000 ms"

    alerts, _ = await _settle_watched(
        measures=(),
        thresholds={
            "cost_usd": MeasureThreshold(min_absolute_change=10.0),
            "total_ms": MeasureThreshold(min_relative_change=0.25),
        },
        later_judge="judge-a",
    )
    assert [alert.measure for alert in alerts.alerts] == ["total_ms"], "cost moved less than its own 10 dollars"


async def test_measures_without_thresholds_of_their_own_are_checked_at_the_watch_s_pair() -> None:
    watch = ScheduleWatch(
        measures=["cost_usd"],
        min_absolute_change=0.01,
        min_relative_change=0.5,
        thresholds={
            "total_ms": MeasureThreshold(min_absolute_change=5.0),
            "composite": MeasureThreshold(min_absolute_change=0.01, min_relative_change=0.5),
        },
    )
    assert watch.watched() == {(0.01, 0.5): ["cost_usd", "composite"], (5.0, 0.0): ["total_ms"]}
    assert ScheduleWatch().watched() == {}, "a watch of nothing checks nothing"

    alerts, _ = await _settle_watched(measures=("cost_usd", "total_ms"), later_judge="judge-a")
    assert {alert.measure for alert in alerts.alerts} == {"cost_usd", "total_ms"}, "both moved past the pair's 0.01"


async def test_a_watch_naming_a_measure_twice_or_one_the_host_does_not_declare_is_refused() -> None:

    host = _host(_Clock(_START))
    twice = _declaration().model_copy(update={"watch": ScheduleWatch(measures=["cost_usd", "cost_usd"])})
    with pytest.raises(ValidationFailedError, match="each measure once"):
        await schedule_create(host, twice, TOYHOST_SCOPE, created_by="ops")
    unknown = _declaration().model_copy(update={"watch": ScheduleWatch(measures=["no_such"])})
    with pytest.raises(ValidationFailedError, match="no_such"):
        await schedule_create(host, unknown, TOYHOST_SCOPE, created_by="ops")
    unknown_own = ScheduleWatch(thresholds={"no_such": MeasureThreshold(min_absolute_change=1.0)})
    with pytest.raises(ValidationFailedError, match="no_such"):
        await schedule_create(
            host, _declaration().model_copy(update={"watch": unknown_own}), TOYHOST_SCOPE, created_by="ops"
        )
    stored = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    with pytest.raises(ValidationFailedError, match="each measure once"):
        await schedule_update(host, twice, TOYHOST_SCOPE, version=stored.version)
    with pytest.raises(ValidationFailedError, match="no_such"):
        await schedule_update(host, unknown, TOYHOST_SCOPE, version=stored.version)


async def test_a_written_watch_that_could_not_be_read_or_names_a_measure_two_ways_is_refused() -> None:
    """``model_copy`` validates nothing, so what it builds is refused where a schedule is written, created or edited:
    a stored schedule that does not read leaves every schedule in its scope unticked."""
    host = _host(_Clock(_START))
    stored = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    own = ScheduleWatch(measures=["cost_usd"], thresholds={"total_ms": MeasureThreshold(min_absolute_change=5.0)})
    below = MeasureThreshold().model_copy(update={"min_absolute_change": -1.0})
    for watch, match in (
        (own.model_copy(update={"measures": ["cost_usd", "total_ms"]}), "both in watch.measures and"),
        (own.model_copy(update={"thresholds": {"total_ms": below}}), "not a size of move"),
        (own.model_copy(update={"min_relative_change": float("nan")}), "not a size of move"),
    ):
        declaration = _declaration().model_copy(update={"watch": watch})
        with pytest.raises(ValidationFailedError, match=match):
            await schedule_create(
                host, declaration.model_copy(update={"name": "another"}), TOYHOST_SCOPE, created_by="ops"
            )
        with pytest.raises(ValidationFailedError, match=match):
            await schedule_update(host, declaration, TOYHOST_SCOPE, version=stored.version)


async def test_a_written_cadence_that_could_not_be_read_is_refused() -> None:
    """A cadence's daily/deploy rule is checked where a schedule is written, not only when a cadence is built:
    ``model_copy`` runs no validator, and a stored cadence the read refuses leaves every schedule in its scope
    unticked."""
    host = _host(_Clock(_START))
    stored = await schedule_create(host, _declaration(), TOYHOST_SCOPE, created_by="ops")
    daily = ScheduleCadence(kind="daily", at="06:00", time_zone="UTC")
    for cadence, match in (
        (daily.model_copy(update={"at": None}), "local time it is due at"),
        (daily.model_copy(update={"at": "6am"}), "local time it is due at"),
        (daily.model_copy(update={"time_zone": "Mars/Olympus"}), "IANA zone"),
        (daily.model_copy(update={"kind": "deploy"}), "names no time"),
    ):
        with pytest.raises(ValidationError):
            ScheduleCadence.model_validate(cadence.model_dump())
        declaration = _declaration().model_copy(update={"cadence": cadence})
        with pytest.raises(ValidationFailedError, match=match):
            await schedule_create(
                host, declaration.model_copy(update={"name": "another"}), TOYHOST_SCOPE, created_by="ops"
            )
        with pytest.raises(ValidationFailedError, match=match):
            await schedule_update(host, declaration, TOYHOST_SCOPE, version=stored.version)
    assert [schedule.declaration.name for schedule in await schedules_list(host, TOYHOST_SCOPE)] == ["nightly"]


async def test_a_watch_may_name_a_judged_dimension_of_its_template_and_no_other() -> None:
    """A dimension is admitted by the template's rubric before any run is scored on it, and a name the rubric does not
    declare is refused where the schedule is written, naming where a dimension comes from."""
    host = _host(_Clock(_START))
    dimension = "extraction.layout_fidelity"
    watching = _declaration().model_copy(update={"watch": ScheduleWatch(measures=[dimension])})

    with pytest.raises(ValidationFailedError, match=dimension) as refused:
        await schedule_create(host, watching, TOYHOST_SCOPE, created_by="ops")
    assert "template's rubric" in (refused.value.remedy or "")

    rubric = [declared(RubricDim(name=dimension, description="keeps the layout", scale="ordinal"))]
    off_loop(host.eval_host.storage.save_template, _TEMPLATE.model_copy(update={"rubric": rubric}))
    stored = await schedule_create(host, watching, TOYHOST_SCOPE, created_by="ops")
    assert stored.declaration.watch.measures == [dimension]


async def test_a_stored_watch_naming_a_measure_two_ways_reads_is_ticked_and_is_checked_at_the_pair() -> None:
    """What a build from before ``thresholds`` can store: it keeps the field unread and edits ``measures``."""
    own = ScheduleWatch(
        measures=["cost_usd"],
        min_absolute_change=0.01,
        thresholds={"total_ms": MeasureThreshold(min_absolute_change=1e6)},
    )
    overlap = own.model_copy(update={"measures": ["cost_usd", "total_ms"]})
    assert ScheduleWatch.model_validate(overlap.model_dump()) == overlap
    assert overlap.watched() == {(0.01, 0.0): ["cost_usd", "total_ms"]}

    alerts, outcomes = await _settle_watched(
        measures=("cost_usd", "total_ms"),
        thresholds={"total_ms": MeasureThreshold(min_absolute_change=1e6)},
        later_judge="judge-a",
    )
    assert {alert.measure for alert in alerts.alerts} == {"cost_usd", "total_ms"}, "latency is held to the pair's 0.01"
    assert outcomes.outcomes == [], "the scope is read: no outcome says it was not"


def test_a_stored_schedule_round_trips_its_per_measure_thresholds() -> None:
    watch = ScheduleWatch(
        measures=["total_ms"],
        thresholds={
            "composite": MeasureThreshold(min_absolute_change=0.05),
            "cost_usd": MeasureThreshold(min_relative_change=0.25),
        },
    )
    declaration = _declaration().model_copy(update={"watch": watch})
    at = "2026-11-28T05:00:00+00:00"
    schedule = EvalSchedule(
        id=schedule_doc_id(declaration.name),
        scope_id=_WATCH_SCOPE,
        version=1,
        declaration=declaration,
        active_since=at,
        created_by="ops",
        created_at=at,
        updated_at=at,
    )
    assert EvalSchedule.from_dict(schedule.to_dict()) == schedule
    stored = schedule.to_dict()
    assert stored["declaration"]["watch"]["measures"] == ["total_ms"], "what a v17.12 ticker checks, at the pair alone"
    del stored["declaration"]["watch"]["thresholds"]  # as v17.12 stored it
    assert EvalSchedule.from_dict(stored).declaration.watch.thresholds == {}
    stored["declaration"]["watch"]["measures"] = ["cost_usd", "cost_usd"]  # v17.12 let a watch name a measure twice
    assert EvalSchedule.from_dict(stored).declaration.watch.measures == ["cost_usd", "cost_usd"]


class _ReadFails(InMemoryDocumentStore):
    """Fails the next read of one document type, once, as a store that times out."""

    def __init__(self) -> None:
        super().__init__()
        self.failing: str | None = None

    def by_doc_type(
        self,
        doc_type: str,
        scope_id: str,
        *,
        order_by: str | None = None,
        descending: bool = True,
        limit: int | None = None,
        after: tuple[Any, str] | None = None,
        exclude: Sequence[str] = (),
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        if doc_type == self.failing:
            self.failing = None
            raise StorageError("the store did not answer")
        return super().by_doc_type(
            doc_type,
            scope_id,
            order_by=order_by,
            descending=descending,
            limit=limit,
            after=after,
            exclude=exclude,
            field_in=field_in,
            **field_eq,
        )


@pytest.mark.parametrize("failing", ["eval_schedule", "eval_schedule_fire"])
async def test_a_deploy_whose_tick_failed_is_ticked_again_by_the_next_tick_once(failing: str) -> None:
    """Flips if a deploy named once, as the host loop names it, is lost with the tick that failed to read the store:
    that build's schedule never ran, and nothing recorded it. Failed at the scope's schedules, and at one's slots."""
    clock, store = _Clock(_START), _ReadFails()
    host = _host(clock, store=store)
    await schedule_create(host, _declaration(cadence=ScheduleCadence(kind="deploy")), TOYHOST_SCOPE, created_by="ops")
    ticker = _ticker(host)
    store.failing = failing

    await _tick(ticker, clock, _START + timedelta(minutes=5), deploy="build-2")
    assert store.failing is None and _fires(host) == [], "the control: the deploy's own tick failed"
    await _tick(ticker, clock, _START + timedelta(minutes=6))
    await _tick(ticker, clock, _START + timedelta(minutes=7))

    assert [fire.slot for fire in _fires(host)] == ["deploy:build-2"]
    assert len(_runs(host)) == 1


async def test_a_deploy_schedule_made_daily_misses_no_day_from_before_it_was_daily() -> None:
    """Flips if a schedule's change from deploy to daily leaves it active since its creation: every day since, on none
    of which it was due, reads as missed or as records reset."""
    month_ago = _START - timedelta(days=30)
    clock = _Clock(month_ago)
    host = _host(clock)
    deployed = _declaration(cadence=ScheduleCadence(kind="deploy"))
    created = await schedule_create(host, deployed, TOYHOST_SCOPE, created_by="ops")
    clock.at = _START
    same = await schedule_update(host, deployed, TOYHOST_SCOPE, version=created.version)
    assert same.active_since == created.active_since, "an edit that keeps the cadence's kind keeps its days"

    daily = await schedule_update(host, _declaration(), TOYHOST_SCOPE, version=same.version)
    outcomes = _Outcomes()
    await _tick(_ticker(host, outcomes), clock, _START.replace(hour=6, minute=30))

    assert daily.active_since == _START.isoformat()
    assert [fire.slot for fire in _fires(host)] == ["daily:2026-11-29"]
    assert outcomes.kinds() == [], "no day before the change is missed, and no record was reset"


async def test_a_daily_schedule_moved_to_a_later_time_launches_nothing_for_a_day_before_the_move() -> None:
    """Flips if a new time is read back over the days before the edit: a schedule created after 09:00 for 09:00, and
    moved to 23:00 the next morning, launched a paid run at once, for the night before."""
    created_at = _START.replace(hour=10, minute=0)
    clock = _Clock(created_at)
    host = _host(clock)
    at_nine = _declaration(cadence=ScheduleCadence(kind="daily", at="09:00", time_zone="UTC"))
    created = await schedule_create(host, at_nine, TOYHOST_SCOPE, created_by="ops")
    clock.at = created_at + timedelta(hours=22)
    late = _declaration(cadence=ScheduleCadence(kind="daily", at="23:00", time_zone="UTC"))
    await schedule_update(host, late, TOYHOST_SCOPE, version=created.version)

    ticker = _ticker(host)
    await _tick(ticker, clock, clock.at + timedelta(minutes=1))
    assert _fires(host) == [], "nothing was due at 23:00 before the edit"
    due = clock.at.replace(hour=23, minute=1)
    await _tick(ticker, clock, due)
    assert [fire.slot for fire in _fires(host)] == [f"daily:{due.date().isoformat()}"]
