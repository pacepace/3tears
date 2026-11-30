"""The testing kit's recording launcher: a schedule ticker built with it launches nothing and records what it would.

A host's test of its own trigger builds the ticker with ``launcher=RecordingLauncher()`` rather than patching the
launch door. Driven over the toy host's operations host with the store's clock set by hand, as the schedule tests are.
"""

from __future__ import annotations

from datetime import UTC, datetime

from threetears.evals.ops import (
    CaseSetMint,
    LaunchArguments,
    OpsHost,
    ScheduleOutcome,
    ScheduleTicker,
    case_set_mint,
    schedule_create,
)
from threetears.evals.schema import ScheduleCadence, ScheduleDeclaration, ScheduledLaunch, ScheduleStamp
from threetears.evals.testing import RecordedLaunch, RecordingLauncher
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template, toyhost_test_cases
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import ops_fixture

TEMPLATE = toyhost_template()
CREATED = datetime(2026, 11, 29, 5, 0, tzinfo=UTC)
MONITORING = TOYHOST_LAUNCH_SETTINGS.model_copy(
    update={"monitoring_max_cost_usd": 1.0, "monitoring_day_cap_usd": 2.0, "monitoring_max_cases": 10}
)


class StoreClock:
    """The store's clock, set by the test."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class KeptOutcomes:
    """Keeps every schedule outcome it is handed."""

    def __init__(self) -> None:
        self.outcomes: list[ScheduleOutcome] = []

    async def __call__(self, outcome: ScheduleOutcome) -> None:
        self.outcomes.append(outcome)


def built_host(clock: StoreClock) -> OpsHost:
    host = ops_fixture(generation=False, settings=MONITORING, clock=clock).host
    cases = toyhost_test_cases(TEMPLATE)
    for case in cases:
        host.eval_host.storage.save_test_case(case)
    case_set_mint(
        host.eval_host,
        CaseSetMint(case_set="monitor", template_id=TEMPLATE.id, test_case_ids=[case.id for case in cases][:3]),
        TOYHOST_SCOPE,
    )
    return host


async def test_a_ticker_built_with_the_recording_launcher_launches_nothing_and_records_the_launch() -> None:
    clock = StoreClock(CREATED)
    host = off_loop(built_host, clock)
    schedule = await schedule_create(
        host,
        ScheduleDeclaration(
            name="nightly",
            launch=ScheduledLaunch(
                template_id=TEMPLATE.id,
                subject_id=TOYHOST_SUBJECT.subject_id,
                models=[RUN_MODELS[0]],
                case_set_name="monitor",
                case_set_version=1,
                max_cost_usd=1.0,
                max_metered_calls=10,
            ),
            cadence=ScheduleCadence(kind="daily", at="06:00", time_zone="UTC"),
            environment="test",
        ),
        TOYHOST_SCOPE,
        created_by="ops",
    )
    launches = RecordingLauncher()
    outcomes = KeptOutcomes()
    ticker = ScheduleTicker(
        host=host, environment="test", scope_ids=[TOYHOST_SCOPE], outcomes=outcomes, launcher=launches
    )

    clock.at = CREATED.replace(hour=6, minute=30)  # past the schedule's 06:00
    tick = await ticker.tick()

    [launch] = launches.launches
    [fire] = tick.decided
    assert launch == RecordedLaunch(
        arguments=launch.arguments,
        scope_id=TOYHOST_SCOPE,
        schedule=ScheduleStamp(schedule_id=schedule.id, version=1, fire_id=fire.id),
        launch_id=fire.launch_id or "",
    )
    assert launch.arguments.template_id == TEMPLATE.id
    assert launch.arguments.spend_mode == "monitoring"
    assert launch.arguments.models == [RUN_MODELS[0]]
    storage = host.eval_host.storage
    scheduled = [run for run in off_loop(storage.query_eval_runs, TOYHOST_SCOPE) if run.schedule is not None]
    assert scheduled == [], "nothing ran: the runs stored are the corpus's own"
    [stored] = off_loop(storage.query_schedule_fires, TOYHOST_SCOPE)
    assert (stored.state, stored.launch_id) == ("launched", launch.launch_id)
    assert outcomes.outcomes == []


async def test_the_recording_launcher_mints_an_id_when_its_caller_names_none() -> None:
    launches = RecordingLauncher()
    host = off_loop(built_host, StoreClock(CREATED))
    arguments = LaunchArguments(template_id=TEMPLATE.id, subject_id=TOYHOST_SUBJECT.subject_id, models=[RUN_MODELS[0]])

    started = await launches(host, arguments, TOYHOST_SCOPE)

    [launch] = launches.launches
    assert launch.schedule is None and launch.launch_id
    [job] = started.jobs
    assert (job.job_id, job.kind, job.target_id) == (f"launch:{launch.launch_id}", "launch", TEMPLATE.id)
