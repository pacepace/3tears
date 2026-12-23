"""Scheduled runs: a stored schedule, and the one entry point a host's trigger calls, :meth:`ScheduleTicker.tick`.

A schedule (:class:`~threetears.evals.schema.EvalSchedule`) is one launch over a pinned case-set version, declared
once and versioned, that a host's trigger re-runs unattended in ``monitoring`` mode. The engine owns everything but
the trigger: deciding a schedule is due, launching it through the ordinary launch door (:func:`run_launch`, with every
cap it holds a launch to), the day's cap, stopping a stuck schedule, and handing every outcome on. The host owns when
it calls :meth:`ScheduleTicker.tick`, what the figures are (:class:`~threetears.evals.run.LaunchSettings`), and the
sinks the outcomes reach.

**Due-ness is in the store.** Each due slot of a schedule (a local day for ``daily``, a deploy for ``deploy``) is
decided by one record, :class:`~threetears.evals.schema.EvalScheduleFire`, written create-only under the schedule's id
and the slot's. So any number of processes may tick at any rate: of two ticks at one slot exactly one launches, and a
restart between two ticks neither launches a slot twice nor leaves one undecided. A tick:

1. **Settles** each of the schedule's unfinished slots whose launch has ended, recording how (the first of its runs
   that did not complete, in arm order, or ``completed``), with a conditional write: whichever process lands it hands
   the outcome on. A slot's launch id is minted and recorded when the slot is claimed, before anything launches, so
   a launch is always found by its slot: a slot still ``claimed`` once :attr:`ScheduleTicker.claim_timeout_s` has
   passed is moved on to ``launched`` when its launch started (the process recording it stopped, or its write
   failed), and settled ``lost`` only when it never started.
2. **Suspends** a schedule whose last ``suspend_after`` settled outcomes (since it last became active) were all other
   than ``completed`` (:data:`~threetears.evals.schema.schedule.SUSPENDING_OUTCOMES`; a skip and a miss neither count
   nor break the run). It launches nothing until an operator resumes it (:func:`schedule_resume`), and the
   suspension is handed on once.
3. **Records each missed day** as ``missed``: a daily slot whose day passed with no tick. No later slot catches it up.
   A miss is recorded only where the store shows the day passed undecided: a day after the schedule's latest stored
   slot, or, where it has none, at most the one day before the latest due one. A schedule with no stored slot that
   became active longer ago than that has lost its slot records (its core records were reset) or never had them
   written, so the store cannot say whether those days launched: none of them is recorded, and one ``records_reset``
   outcome says so, handed on by the tick that decides its latest slot.
4. **Decides the latest due slot**: ``skipped`` when the schedule's previous launch is unfinished (no overlap);
   ``refused`` when its arguments pass a monitoring figure or its runs at their full caps would pass what is left of
   the day's cap, or when the launch door refuses it; else launched.

**The day's cap** (:attr:`~threetears.evals.run.LaunchSettings.monitoring_day_cap_usd`) is held over every scope the
ticker names, the host's environment: the UTC day's recorded spend of scheduled runs, every unfinished one at its full
cap, and the new launch's runs at theirs. A slot holds its share from the moment it is claimed, so two processes
deciding two schedules at once both count each other's claim; where both claimed before either read, both are refused
rather than either spending past the cap.

**Every outcome other than completed reaches the host's** :class:`ScheduleSink`: a launch that ended otherwise, a skip,
a refusal, a missed day, a suspension, every watched measure a completed run could not be checked on (``unwatched``,
with each measure and why), and the boundary a completed run lands across (a pinned input moved since the
schedule's previous completed run: its template, case set, judge, simulator, model or rig). A completed run with no
boundary is checked by a :class:`~threetears.evals.ops.RegressionWatch` built from the schedule's
:class:`~threetears.evals.schema.ScheduleWatch` against that previous run alone (the schedule's own series: never a
hand launch or another schedule's run between them), whose alerts reach the host's :class:`RegressionSink`; across a
boundary nothing is read as a regression, and a schedule's first completed run is compared with nothing. A schedule
that states :class:`~threetears.evals.schema.ScheduleBars` has every completed run, after its boundary is decided,
read against its behaviour's registered bars over its window of completed runs, on its frozen cases
(:mod:`~threetears.evals.ops.schedule_bars`): one ``bars`` outcome hands on each verdict its ``fail_on`` names and
each bar it could not check, and a slot whose bars all cleared hands on nothing. A sink that raises is logged, and
changes no record and no later delivery.

**A hand run of a schedule** (:func:`schedule_run_now`) launches its stored arguments in ``apparatus`` mode: it is
not a slot, counts toward no day cap and no suspension, and its runs record the schedule beside the mode.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import Field

from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.reporting import METRIC_TOTAL_MS
from threetears.evals.kernel.errors import (
    AdmissionRefusedError,
    ConflictError,
    NotFoundError,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.list_pages import LIST_PAGE_SIZE
from threetears.evals.kernel.metrics import is_code_graded
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.run_pages import iter_stored_results
from threetears.evals.kernel.storage import EvalStorage, UnreadableRunError
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import JobsStarted, job_poll, launch_job_id
from threetears.evals.ops.regressions import (
    RegressionAlert,
    RegressionSink,
    RegressionWatch,
    UncheckedMeasure,
    WatchReading,
)
from threetears.evals.ops.runs import LaunchArguments, RunLauncher, run_launch
from threetears.evals.ops.schedule_bars import (
    ScheduleBarReading,
    ScheduleBarVerdict,
    read_schedule_bars,
    refuse_unreadable_bars,
)
from threetears.evals.run.launch import LaunchSettings
from threetears.evals.run.launch_job import EvalLaunch
from threetears.evals.run.resume import counted_spend
from threetears.evals.run.runner import StoredCell
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import (
    RubricScale,
    SPEND_MODES,
    TERMINAL_RUN_STATUSES,
    EvalRun,
    RoleUsage,
    ScheduleStamp,
    SpendMode,
    comparable_settings,
)
from threetears.evals.schema.schedule import (
    SUSPENDING_OUTCOMES,
    CadenceKind,
    EvalSchedule,
    EvalScheduleFire,
    FireOutcome,
    FireState,
    ScheduleCadence,
    ScheduleDeclaration,
    ScheduledLaunch,
    ScheduleSuspension,
    ScheduleWatch,
    schedule_doc_id,
)

log = get_logger(__name__)

#: How long a slot claimed and never launched waits before it is settled ``lost``: far past the few seconds a claim
#: takes to become a launch, so only a process that stopped in between leaves one this old.
_CLAIM_TIMEOUT_S: Final = 600.0

#: How many of a schedule's latest slots a tick reads to find its last day and its run of outcomes: past any
#: ``suspend_after`` a person would declare.
_RECENT_SLOTS: Final = 200

#: What a slot's record says when it was claimed and never launched.
_CLAIM_LAPSED = "the process that claimed this slot stopped before it launched anything"

#: A run's recorded inputs that, moved between two of a schedule's completed runs, put a boundary between them.
_PINNED_INPUTS: Final[tuple[str, ...]] = (
    "template_digest",
    "case_set",
    "candidate_model",
    "judge_model",
    "effective_judges",
    "judge_config_ids",
    "simulator_model",
    "overlays",
    "apparatus_settings",
)

#: How a run's ending reads as a slot's outcome.
_RUN_ENDINGS: Final[dict[str, FireOutcome]] = {
    "failed": "failed",
    "cancelled": "cancelled",
    "budget_stopped": "budget_stopped",
    "exhausted": "exhausted",
}

#: What a sink is handed: every outcome of a slot but ``completed``, a suspension, a boundary a completed run
#: landed across, the watched measures a completed run's check could not check (``unwatched``), and the bar verdicts
#: a completed run's window failed it by or could not decide (``bars``).
ScheduleOutcomeKind = Literal[
    "failed",
    "lost",
    "cancelled",
    "budget_stopped",
    "exhausted",
    "timed_out",
    "refused",
    "skipped",
    "missed",
    "suspended",
    "boundary",
    "records_reset",
    "unread",
    "unwatched",
    "bars",
]


class ScheduleOutcome(EvalBaseModel):
    """One outcome of a schedule a host hears about: which schedule and slot, what happened, and why."""

    scope_id: str = Field(description="The scope the schedule lives in.")
    schedule_id: str | None = Field(
        default=None, description="The schedule's id; None for an `unread` scope, whose schedules could not be read."
    )
    schedule_name: str | None = Field(default=None, description="The schedule's name; None for an `unread` scope.")
    schedule_version: int | None = Field(
        default=None,
        description="The version the slot was decided at, or the schedule's current one; None for an `unread` scope.",
    )
    slot: str | None = Field(
        default=None,
        description="The slot (`daily:<date>`, `deploy:<id>`); None for a suspension and a records reset.",
    )
    outcome: ScheduleOutcomeKind
    reason: str = Field(description="Why, in words an operator acts on.")
    launch_id: str | None = Field(default=None, description="The slot's launch, where it started one.")
    run_ids: list[str] = Field(default_factory=list, description="The launch's runs, in arm order.")
    unchecked: list[UncheckedMeasure] = Field(
        default_factory=list,
        description="For `unwatched`: each watched measure the completed run was not checked on, and why.",
    )
    bars: list[ScheduleBarVerdict] = Field(
        default_factory=list,
        description="For `bars`: each bar verdict on the completed run's window that `bars.fail_on` names, and each "
        "bar that could not be checked, with why. A cleared verdict is never here.",
    )


class ScheduleSink(Protocol):
    """The host's delivery of a schedule's outcome: a message, a page, a ticket. The engine ships none."""

    async def __call__(self, outcome: ScheduleOutcome) -> None:
        """Deliver one outcome.

        :param outcome: What happened to which schedule's slot, and why.
        """
        ...  # pragma: no cover — protocol


class ScheduleTick(EvalBaseModel):
    """What one tick did: each slot record it wrote or moved, and each schedule it suspended."""

    decided: list[EvalScheduleFire] = Field(default_factory=list, description="Slots decided by this tick.")
    settled: list[EvalScheduleFire] = Field(default_factory=list, description="Slots this tick settled.")
    suspended: list[str] = Field(default_factory=list, description="Schedules this tick suspended, by id.")
    unread: list[str] = Field(
        default_factory=list,
        description="Scopes whose schedules this tick could not read, by id: none of their schedules was ticked, and "
        "each was handed to the outcome sink as `unread`. The other scopes were ticked.",
    )


class UnitsSpent(EvalBaseModel):
    """One provider's metered unit, as a role's stored usage rows count it, totalled over the runs of one spend mode.

    Only rows that name a unit (``RoleUsage.provider_unit``) are counted: a token-metered row names none. A row that
    names its unit and reports no count of it is never read as none: its calls are counted apart, as units unknown.
    """

    role: str = Field(description="The usage role the rows were recorded under: `judge`, `external`, and so on.")
    provider: str | None = Field(description="The provider the rows name; None where a row named none.")
    provider_unit: str = Field(description="The unit, as the rows name it: `query` for a web search's, say.")
    units: int = Field(ge=0, description="The units the rows reported, summed.")
    calls: int = Field(ge=0, description="The calls of the rows that reported their units.")
    calls_units_unknown: int = Field(
        default=0, ge=0, description="The calls of the rows that named the unit and reported no count of it."
    )
    rows_uncounted: int = Field(
        default=0, ge=0, description="Rows that named the unit and reported neither a count of it nor their calls."
    )


class SpendByMode(EvalBaseModel):
    """What a scope's runs recorded spending, totalled by the mode their launch stated."""

    scope_id: str
    since: str | None = Field(default=None, description="Only runs created at or after this time; None for all.")
    usd: dict[str, float] = Field(
        description="Dollars by mode: `apparatus`, `decision`, `monitoring`, and `not_stated` for runs stored before "
        "the mode was recorded. Every key is present."
    )
    runs: dict[str, int] = Field(description="Runs counted, by the same keys.")
    unpriced: int = Field(
        default=0,
        description="Attempts whose spend nobody priced (a cell's, or one it was written over), which the dollars "
        "leave out.",
    )
    units: dict[str, list[UnitsSpent]] = Field(
        default_factory=dict,
        description="Metered units by mode, keyed as `usd`, each mode's listed by role, provider and unit: every unit "
        "a stored usage row names, a cell's own rows and those of its re-judges and re-grades alike, whose dollars "
        "`usd` leaves out. Every key is present.",
    )
    attempts_units_unknown: int = Field(
        default=0,
        ge=0,
        description="Rows written over an earlier attempt of their cell (`EvalResult.written_over`): `usd` counts "
        "what those attempts spent, and no stored row keeps their units, so `units` leaves them out.",
    )


async def _off[**P, T](host: OpsHost, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
    """Run a store call on the host's blocking executor."""
    return await run_blocking(host.eval_host.blocking_executor, fn, *args, **kwargs)


async def _deliver_nothing(alert: RegressionAlert) -> None:
    """A sink for a watch built only to check that its measures can be seriesed."""


def _not_found(name: str) -> NotFoundError:
    return NotFoundError("schedule", name, remedy="name a schedule the scope holds, as its host declared it")


def _case_count(host: OpsHost, schedule: ScheduleDeclaration, scope_id: str) -> int:
    """How many cases the schedule's pinned case set holds: what each of its runs plays.

    :raises ValidationFailedError: The case set is not stored, or is another template's.
    """
    launch = schedule.launch
    case_set = host.eval_host.storage.load_case_set(launch.case_set_name, launch.case_set_version, scope_id)
    if case_set is None:
        raise ValidationFailedError(
            f"schedule {schedule.name!r} names case set {launch.case_set_name!r} v{launch.case_set_version}, which "
            "the scope does not hold",
            remedy="call case_sets_list for the template's sets, or case_set_mint to freeze one",
        )
    if case_set.template_id != launch.template_id:
        raise ValidationFailedError(
            f"case set {case_set.name!r} v{case_set.version} holds template {case_set.template_id!r}'s cases, not "
            f"{launch.template_id!r}'s",
            remedy="name a case set of the schedule's own template",
        )
    return len(case_set.test_case_ids)


def _figure_refusals(settings: LaunchSettings, schedule: ScheduleDeclaration, case_count: int) -> list[str]:
    """Each monitoring figure the schedule's launch passes, in words naming the host's setting."""
    launch = schedule.launch
    arms = max(1, len(launch.models))
    refusals: list[str] = []
    # A refusal's figures are no page's: the off-page forms spell them, money in the package's one form.
    forms = PageForms.off_page()
    cost_name = settings.name_of("monitoring_max_cost_usd")
    if settings.monitoring_max_cost_usd is None:
        refusals.append(f"the host declares no monitoring cost figure ({cost_name}), so nothing launches unattended")
    elif launch.max_cost_usd > settings.monitoring_max_cost_usd:
        refusals.append(
            f"its runs' cost cap {forms.money_total(launch.max_cost_usd).text} is above the monitoring figure "
            f"{forms.money_total(settings.monitoring_max_cost_usd).text} ({cost_name})"
        )
    if settings.monitoring_day_cap_usd is None:
        refusals.append(
            f"the host declares no monitoring day cap ({settings.name_of('monitoring_day_cap_usd')}), so nothing "
            "launches unattended"
        )
    if (unstated := _unstated_metered_ceiling(settings, schedule)) is not None:
        refusals.append(unstated)
    limits: tuple[tuple[str, int | None, int, str], ...] = (
        ("monitoring_max_cases", settings.monitoring_max_cases, case_count, "cases"),
        ("monitoring_max_k_runs", settings.monitoring_max_k_runs, launch.k_runs, "repeats of each case"),
        ("monitoring_max_arms", settings.monitoring_max_arms, arms, "arms"),
    )
    for setting, limit, value, what in limits:
        if limit is not None and value > limit:
            refusals.append(
                f"it asks {value} {what}, above the monitoring figure of {limit} ({settings.name_of(setting)})"
            )
    return refusals


def _unstated_metered_ceiling(settings: LaunchSettings, schedule: ScheduleDeclaration) -> str | None:
    """Why a schedule that states no metered-call ceiling is refused on a host with metered tools, or None.

    An unattended run's caps are stated, never inherited: a host's later change to its own ceiling must not move what
    a scheduled run may call. Only a host that declares no metered tools (``LaunchSettings.max_metered_calls`` None)
    takes a schedule stating none, since its runs may make no metered call at all.
    """
    if settings.max_metered_calls is None or schedule.launch.max_metered_calls is not None:
        return None
    return (
        f"its launch states no max_metered_calls on a host with metered tools ({settings.name_of('max_metered_calls')}),"
        " so its runs would inherit the host's ceiling"
    )


def _template_rubric(host: OpsHost, declaration: ScheduleDeclaration, scope_id: str) -> dict[str, RubricScale]:
    """The judged rubric dimensions of the template the schedule plays, with each one's scale: the dimensions its
    watch may name. Empty when the template is not stored, so a dimension is then refused as unknown."""
    template = host.eval_host.storage.load_template(declaration.launch.template_id, scope_id)
    return {} if template is None else {dimension.name: dimension.scale for dimension in template.rubric}


def _refuse_figures(host: OpsHost, declaration: ScheduleDeclaration, scope_id: str) -> None:
    """Refuse a declaration its host's monitoring figures would refuse at every tick, a cadence or a watch that cannot
    run.

    :raises ValidationFailedError: As above; a launch stating no metered-call ceiling on a host with metered tools
        first, with a remedy naming the field.
    """
    if (defect := declaration.cadence.defect()) is not None:
        raise ValidationFailedError(
            f"schedule {declaration.name!r} states a cadence that could not be read back: {defect}",
            remedy="state the cadence as ScheduleCadence builds it: a daily one at HH:MM in an IANA zone, a deploy "
            "one with no time",
        )
    settings = host.launch.settings()
    if (unstated := _unstated_metered_ceiling(settings, declaration)) is not None:
        raise ValidationFailedError(
            f"schedule {declaration.name!r} is refused: {unstated}",
            remedy=f"state launch.max_metered_calls on the schedule, at most the host's "
            f"{settings.name_of('max_metered_calls')} ({settings.max_metered_calls})",
        )
    if refusals := _figure_refusals(settings, declaration, _case_count(host, declaration, scope_id)):
        raise ValidationFailedError(
            f"schedule {declaration.name!r} would be refused at every tick: {'; '.join(refusals)}",
            remedy="lower the schedule's caps, cases, repeats or arms to the monitoring figures, or ask the host's "
            "operator to set them",
        )
    named = declaration.watch.measures
    if repeated := sorted({measure for measure in named if named.count(measure) > 1}):
        raise ValidationFailedError(
            f"schedule {declaration.name!r} watches each measure once, and {repeated} repeat",
            remedy="name each measure once in watch.measures",
            details={"measures": repeated},
        )
    own = declaration.watch.thresholds
    if both := sorted(set(named) & set(own)):
        raise ValidationFailedError(
            f"schedule {declaration.name!r} watches {both} both in watch.measures and in watch.thresholds",
            remedy="leave a measure with figures of its own out of watch.measures",
            details={"measures": both},
        )
    # A watch edited by model_copy was validated by nothing, and a figure the stored read refuses makes the schedule
    # unreadable, which leaves every schedule in its scope unticked.
    stated = [
        ("watch", declaration.watch.min_absolute_change, declaration.watch.min_relative_change),
        *((measure, at.min_absolute_change, at.min_relative_change) for measure, at in own.items()),
    ]
    if bad := sorted(name for name, absolute, relative in stated if not (absolute >= 0.0 and relative >= 0.0)):
        raise ValidationFailedError(
            f"schedule {declaration.name!r} states a regression figure that is not a size of move: {bad}",
            remedy="state each min_absolute_change and min_relative_change as 0 or more",
            details={"figures": bad},
        )
    if judge_graded := sorted(
        measure
        for measure in [*named, *own]
        if (descriptor := host.eval_host.profile.measures.get(measure)) is not None
        and not is_code_graded(descriptor, host.eval_host.profile.measures)
    ):
        raise ValidationFailedError(
            f"schedule {declaration.name!r} watches {judge_graded}, host measures a judge grades: such a measure names "
            "no rubric dimension whose judges can be looked up, so it could never be checked",
            remedy="watch the rubric dimension the measure is read from, by its name, instead",
            details={"measures": judge_graded},
        )
    refuse_unreadable_bars(declaration, host.eval_host.profile.bars)
    if every := [*named, *own]:
        try:
            RegressionWatch(
                host=host.eval_host,
                sink=_deliver_nothing,
                measures=every,
                rubric_dimensions=_template_rubric(host, declaration, scope_id),
            )
        except ValueError as unseriesable:
            raise ValidationFailedError(
                f"schedule {declaration.name!r} watches a measure its runs cannot be checked on: {unseriesable}",
                remedy="name measures scope_history accepts, or a judged dimension of the schedule's template's rubric",
            ) from unseriesable


def _warn_of_contended_latency(declaration: ScheduleDeclaration) -> None:
    """Warn of a latency watch on a launch that does not declare latency under test.

    Such a launch runs its cells side by side wherever its kind can, marks them concurrent, and the history then withholds
    their latency, so the watch has no step to compare and says so on each run as ``unwatched``. Not refused: a launch
    one cell wide with nothing beside it is unmarked and is checked.
    """
    watched = {*declaration.watch.measures, *declaration.watch.thresholds}
    if METRIC_TOTAL_MS in watched and not declaration.launch.measure_latency:
        log.warning(
            "eval.schedule %r watches %s without launch.measure_latency: where its cells run side by side their "
            "latency is withheld as read under concurrency, and each such run reports %s unwatched; declare "
            "measure_latency for latency to be read serially",
            declaration.name,
            METRIC_TOTAL_MS,
            METRIC_TOTAL_MS,
        )


async def schedule_create(
    host: OpsHost, declaration: ScheduleDeclaration, scope_id: str, *, created_by: str
) -> EvalSchedule:
    """Store a new schedule at version 1, active from now.

    :param host: The host.
    :param declaration: What the schedule launches, when, where, and when it stops itself.
    :param scope_id: The scope it lives in, and its runs.
    :param created_by: Who declared it.
    :return: The stored schedule.
    :raises ValidationFailedError: Its case set is not the template's or not stored, its launch states no
        ``max_metered_calls`` on a host with metered tools, a monitoring figure refuses it, or a watched measure cannot
        be seriesed.
    :raises ConflictError: A schedule of that name already exists in the scope.
    """
    storage = host.eval_host.storage
    await _off(host, _refuse_figures, host, declaration, scope_id)
    _warn_of_contended_latency(declaration)
    now = (await _off(host, storage.store_time)).isoformat()
    schedule = EvalSchedule(
        id=schedule_doc_id(declaration.name),
        scope_id=scope_id,
        version=1,
        declaration=declaration,
        active_since=now,
        created_by=created_by,
        created_at=now,
        updated_at=now,
    )
    await _off(host, storage.save_schedule, schedule, create_only=True)
    return schedule


async def _changed(
    host: OpsHost, name: str, scope_id: str, change: Callable[[EvalSchedule, str], EvalSchedule]
) -> EvalSchedule:
    """Read a schedule, change it and write it back conditionally on what was read.

    :raises NotFoundError: No schedule of that name.
    :raises ConflictError: It moved between the read and the write.
    """
    storage = host.eval_host.storage
    stored, etag = await _off(host, storage.load_schedule_with_etag, schedule_doc_id(name), scope_id)
    if stored is None:
        raise _not_found(name)
    now = (await _off(host, storage.store_time)).isoformat()
    changed = change(stored, now).model_copy(update={"updated_at": now})
    await _off(host, storage.save_schedule, changed, if_match=etag)
    return changed


async def schedule_update(
    host: OpsHost, declaration: ScheduleDeclaration, scope_id: str, *, version: int
) -> EvalSchedule:
    """Edit a schedule: its declaration replaced, at the next version. A new cadence is active from now.

    :param host: The host.
    :param declaration: The schedule's declaration in full; its name names the schedule edited.
    :param scope_id: The scope it lives in.
    :param version: The version the edit was made against: refused when the schedule has moved past it.
    :return: The schedule at its new version.
    :raises NotFoundError: No schedule of that name.
    :raises ConflictError: Its version is no longer ``version``.
    :raises ValidationFailedError: As :func:`schedule_create` refuses a declaration.
    """
    await _off(host, _refuse_figures, host, declaration, scope_id)
    _warn_of_contended_latency(declaration)

    def edit(stored: EvalSchedule, now: str) -> EvalSchedule:
        if stored.version != version:
            raise ConflictError(
                f"schedule {declaration.name!r} is at version {stored.version}, not {version}",
                remedy="read the schedule again and edit the version it is at",
            )
        edited: dict[str, Any] = {"version": stored.version + 1, "declaration": declaration}
        if stored.declaration.cadence != declaration.cadence:
            # It was due at no time of the new cadence before this edit, so none of those is missed, or launched late.
            edited["active_since"] = now
        return stored.model_copy(update=edited)

    return await _changed(host, declaration.name, scope_id, edit)


async def schedule_pause(host: OpsHost, name: str, scope_id: str) -> EvalSchedule:
    """Pause a schedule: its ticks launch nothing, and record no missed day, until it is resumed.

    :raises NotFoundError: No schedule of that name.
    """
    return await _changed(host, name, scope_id, lambda stored, now: stored.model_copy(update={"paused": True}))


async def schedule_resume(host: OpsHost, name: str, scope_id: str) -> EvalSchedule:
    """Resume a paused or suspended schedule, active from now: no day before now is missed, and no outcome before now
    counts toward its next suspension.

    :raises NotFoundError: No schedule of that name.
    """
    return await _changed(
        host,
        name,
        scope_id,
        lambda stored, now: stored.model_copy(update={"paused": False, "suspended": None, "active_since": now}),
    )


async def schedules_list(host: OpsHost, scope_id: str) -> list[EvalSchedule]:
    """Every schedule in a scope, oldest first."""
    return await _off(host, host.eval_host.storage.query_schedules, scope_id)


async def schedule_fires(host: OpsHost, name: str, scope_id: str, *, limit: int = 30) -> list[EvalScheduleFire]:
    """A schedule's latest slot records, the latest due first.

    :raises NotFoundError: No schedule of that name.
    """
    storage = host.eval_host.storage
    stored, _ = await _off(host, storage.load_schedule_with_etag, schedule_doc_id(name), scope_id)
    if stored is None:
        raise _not_found(name)
    return await _off(host, storage.query_schedule_fires, scope_id, schedule_id=stored.id, latest=limit)


def _launch_arguments(schedule: EvalSchedule, spend_mode: SpendMode) -> LaunchArguments:
    """The schedule's launch as the launch door takes it."""
    launch: ScheduledLaunch = schedule.declaration.launch
    return LaunchArguments(
        template_id=launch.template_id,
        subject_id=launch.subject_id,
        models=list(launch.models),
        k_runs=launch.k_runs,
        overlays=launch.overlays,
        apparatus_settings=launch.apparatus_settings,
        max_cost_usd=launch.max_cost_usd,
        max_metered_calls=launch.max_metered_calls,
        judge_model=launch.judge_model,
        simulator_model=launch.simulator_model,
        cell_timeout_s=launch.cell_timeout_s,
        case_set_name=launch.case_set_name,
        case_set_version=launch.case_set_version,
        measure_latency=launch.measure_latency,
        arm_schedule=launch.arm_schedule,
        spend_mode=spend_mode,
    )


async def schedule_run_now(host: OpsHost, name: str, scope_id: str) -> JobsStarted:
    """Run a schedule's stored launch now, by hand, as an ``apparatus`` launch.

    Not a slot: it counts toward no day cap and no suspension, and its outcome reaches no schedule sink. Its runs record
    the schedule and its version beside their mode.

    :raises NotFoundError: No schedule of that name.
    :raises ValidationFailedError: Any refusal the launch door makes.
    :raises AdmissionRefusedError: The runs would pass the host's admission ceiling.
    """
    stored, _ = await _off(host, host.eval_host.storage.load_schedule_with_etag, schedule_doc_id(name), scope_id)
    if stored is None:
        raise _not_found(name)
    stamp = ScheduleStamp(schedule_id=stored.id, version=stored.version)
    return await run_launch(host, _launch_arguments(stored, "apparatus"), scope_id, schedule=stamp)


#: ``(role, provider, unit)`` -> ``[units, calls, calls with units unknown, rows counting neither]``.
type _UnitTotals = dict[tuple[str, str | None, str], list[int]]


def _count_units(rows: Sequence[RoleUsage], totals: _UnitTotals) -> None:
    """Add each row that names a unit to ``totals``: its units where it reported them, else its calls apart. A row of
    only unanswered calls (``RoleUsage.answers_nothing``) is no answer and is skipped, as the run summary skips it."""
    for row in rows:
        if row.provider_unit is None or row.answers_nothing:
            continue
        counts = totals.setdefault((row.role, row.provider, row.provider_unit), [0, 0, 0, 0])
        if row.provider_units is not None:
            counts[0] += row.provider_units
            counts[1] += row.call_count or 0
        elif row.call_count is not None:
            counts[2] += row.call_count
        else:
            counts[3] += 1


def _run_spend(host: OpsHost, run_id: str, scope_id: str, units: _UnitTotals | None = None) -> tuple[float, int, int]:
    """What a run's stored cells spent, as its cost cap counts it (:func:`~threetears.evals.run.resume.counted_spend`),
    how many of the attempts they record nobody priced, and how many rows were written over an attempt whose units
    none keeps; given ``units``, each row's metered units, its re-judges' and re-grades' included, are added to it."""
    cells: list[StoredCell] = []
    written_over = 0
    for result in iter_stored_results(host.eval_host.storage, run_id, scope_id):
        cells.append(StoredCell.from_result(result))
        if units is not None:
            _count_units(result.usage, units)
            for rows in (
                *(again.usage for again in result.judge_rescores),
                *(again.usage for again in result.claim_rescores),
                *(again.usage for again in result.claim_regrades),
            ):
                _count_units(rows, units)
        written_over += result.written_over is not None
    spend = counted_spend(cells)
    return sum(amount for amount in spend if amount is not None), sum(amount is None for amount in spend), written_over


def _unit_order(item: tuple[tuple[str, str | None, str], list[int]]) -> tuple[str, str, str]:
    (role, provider, unit), _ = item
    return role, provider or "", unit


def _runs_since(storage: EvalStorage, scope_id: str, since: str) -> Iterator[EvalRun]:
    """The scope's runs created at or after ``since``, archived ones included, newest first, a page at a time.

    The walk stops at the page that reaches past ``since``, so what it reads grows with the window and not with the
    scope's history, and a lapsed run older than that page is neither read nor settled.

    :param storage: The host's storage.
    :param scope_id: The scope.
    :param since: The window's start, an ISO-8601 time as ``created_at`` is stored.
    :return: The runs.
    :raises UnreadableRunError: A run in the window does not read: a total without it would be wrong.
    """
    after: tuple[Any, str] | None = None
    while True:
        page = storage.query_eval_runs_page(scope_id, limit=LIST_PAGE_SIZE, after=after, include_archived=True)
        if page.unreadable:
            # A refused row states no time, so the rows past the window are read to tell which of them it leaves out.
            older = storage.query_eval_runs_page(
                scope_id, limit=LIST_PAGE_SIZE, after=(since, ""), include_archived=True
            )
            past = {row.row_id for row in older.unreadable}
            if within := [row for row in page.unreadable if row.row_id not in past]:
                raise UnreadableRunError.of_rows(scope_id, within) from within[0].refused
        yield from (run for run in page.runs if run.created_at >= since)
        if page.after is None or (page.after[0] or "") < since:
            return
        after = page.after


def _spend_by_mode(host: OpsHost, scope_id: str, since: str | None) -> SpendByMode:
    modes = [*SPEND_MODES, "not_stated"]
    usd = dict.fromkeys(modes, 0.0)
    runs = dict.fromkeys(modes, 0)
    units: dict[str, _UnitTotals] = {mode: {} for mode in modes}
    unpriced = 0
    unknown = 0
    storage = host.eval_host.storage
    for run in storage.query_eval_runs(scope_id) if since is None else _runs_since(storage, scope_id, since):
        key = run.spend_mode or "not_stated"
        spent, unpriced_cells, written_over = _run_spend(host, run.id, scope_id, units[key])
        usd[key] += spent
        runs[key] += 1
        unpriced += unpriced_cells
        unknown += written_over
    return SpendByMode(
        scope_id=scope_id,
        since=since,
        usd=usd,
        runs=runs,
        unpriced=unpriced,
        units={
            mode: [
                UnitsSpent(
                    role=role,
                    provider=provider,
                    provider_unit=unit,
                    units=counts[0],
                    calls=counts[1],
                    calls_units_unknown=counts[2],
                    rows_uncounted=counts[3],
                )
                for (role, provider, unit), counts in sorted(totals.items(), key=_unit_order)
            ]
            for mode, totals in units.items()
        },
        attempts_units_unknown=unknown,
    )


async def spend_by_mode(host: OpsHost, scope_id: str, *, since: str | None = None) -> SpendByMode:
    """What a scope's runs recorded spending, totalled by the mode their launch stated: dollars, and metered units.

    The dollars are what each run's cost cap counts. The units (``SpendByMode.units``) are every unit a stored usage
    row names, so a host holding an allowance of a provider's units reads them here rather than walking the results. A
    web search port's searches are the ``judge`` rows whose unit is :data:`~threetears.evals.schema.QUERY_UNIT`.
    Spend made outside every run (a claims re-check's searches, case generation) is in neither total: read it with
    :func:`~threetears.evals.ops.scope_out_of_run_spend`.

    Reads every result of every run it counts. With no ``since`` that is the scope's whole history; named, the runs are
    paged newest first and the read stops once it is past ``since``, so it grows with the window.

    :param host: The host.
    :param scope_id: The scope.
    :param since: Only runs created at or after this ISO-8601 time; None counts every run.
    :return: The totals.
    :raises UnreadableRunError: A run it would count does not read under this build's model.
    """
    return await _off(host, _spend_by_mode, host, scope_id, since)


def _due_on(day: date, at: time, zone: ZoneInfo) -> datetime:
    """When a daily cadence is due on a local day, in UTC."""
    return datetime.combine(day, at, tzinfo=zone).astimezone(UTC)


def _daily_slots(
    schedule: EvalSchedule, last_day: date | None, now: datetime
) -> tuple[list[tuple[str, datetime]], tuple[str, datetime] | None]:
    """A daily schedule's days that passed with no slot decided, and its latest due day if it has none yet.

    :param schedule: The schedule.
    :param last_day: The latest local day a slot of it was decided for; None when none was.
    :param now: The tick's time.
    :return: ``(missed, latest)``: each missed day's slot and due time, oldest first; and the latest due day's, or
        None when no day is due that has not been decided.
    """
    cadence: ScheduleCadence = schedule.declaration.cadence
    assert cadence.at is not None, "a daily cadence names its time"
    zone = ZoneInfo(cadence.time_zone)
    hour, minute = (int(part) for part in cadence.at.split(":"))
    at = time(hour, minute)
    today = now.astimezone(zone).date()
    latest = today if _due_on(today, at, zone) <= now else today - timedelta(days=1)
    since = datetime.fromisoformat(schedule.active_since)
    first = since.astimezone(zone).date()
    if _due_on(first, at, zone) < since:
        first += timedelta(days=1)
    start = max(first, last_day + timedelta(days=1)) if last_day is not None else first
    if latest < start:
        return [], None
    missed = [
        (f"daily:{day.isoformat()}", _due_on(day, at, zone))
        for day in (start + timedelta(days=offset) for offset in range((latest - start).days))
    ]
    return missed, (f"daily:{latest.isoformat()}", _due_on(latest, at, zone))


def _pinned(run: EvalRun) -> dict[str, Any]:
    """The inputs of a run that, moved between two completed runs of one schedule, put a boundary between them. Its
    apparatus settings are compared as every recorded setting is (:func:`comparable_settings`): a run stored before the
    engine recorded its replicate and one launched since at replicate 1 are the same set-up."""
    pinned = {name: getattr(run, name) for name in _PINNED_INPUTS}
    pinned["apparatus_settings"] = comparable_settings(run.apparatus_settings)
    return pinned


def _ended_outcome(runs: Sequence[EvalRun]) -> tuple[FireOutcome, str | None]:
    """How a launch's runs ended, as a slot records it: the first that did not complete, in arm order."""
    for run in runs:
        if run.status == "completed":
            continue
        if run.lost is not None:
            return "lost", f"run {run.id} was lost: {run.lost.cause}"
        why = run.budget_stop_reason or run.cancellation_reason or run.failed_because or run.exhausted_because
        if why is None and run.error_details:
            why = run.error_details[0]
        outcome = _RUN_ENDINGS.get(run.status, "failed")
        return outcome, f"run {run.id} ended {run.status}" + (f": {why}" if why else "")
    return "completed", None


@dataclass(kw_only=True)
class ScheduleTicker:
    """The one entry point a host's trigger calls: :meth:`tick` decides and launches whatever is due.

    Build one per environment at boot, once the eval host can launch, and call :meth:`tick` from the host's own
    loop: once with ``deploy=`` when a new build is serving, and every minute or so after. A call that finds nothing due
    reads each schedule and its latest slots and writes nothing. Calls of one ticker are taken one at a time; any
    number of tickers, in any number of processes, may tick one store at once.

    :ivar host: The host the schedules launch on.
    :ivar environment: The environment this process runs in: only a schedule declared for it is ticked.
    :ivar scope_ids: Every scope of the environment: the schedules ticked, and the scopes the day's cap is held over.
    :ivar outcomes: Where every outcome other than ``completed`` is handed; ``None`` hands them nowhere (each is still
        recorded on its slot).
    :ivar regressions: Where a completed scheduled run's regressions are handed; ``None`` checks none.
    :ivar claim_timeout_s: How long a slot claimed and never launched waits before it is settled ``lost``.
    :ivar launcher: What starts a due slot's launch: :func:`run_launch`, with every cap a launch has. A host's test
        hands it :class:`~threetears.evals.testing.RecordingLauncher`, which records the launch and starts nothing.
    """

    host: OpsHost
    environment: str
    scope_ids: Sequence[str]
    outcomes: ScheduleSink | None = None
    regressions: RegressionSink | None = None
    claim_timeout_s: float = _CLAIM_TIMEOUT_S
    launcher: RunLauncher = run_launch
    _serial: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    #: The deploys a failed tick left undecided, by (scope, schedule id), and by (scope, None) for a scope whose
    #: schedules could not be read: each is ticked again until it is decided, or a later deploy takes its place.
    _owed: Mapping[tuple[str, str | None], str] = field(
        default_factory=lambda: MappingProxyType({}), init=False, repr=False
    )

    def __post_init__(self) -> None:
        """Refuse a ticker over no scope, or a blank environment.

        :raises ValueError: As above.
        """
        if not self.scope_ids:
            raise ValueError("a schedule ticker ticks at least one scope; name the environment's scopes")
        if not self.environment.strip():
            raise ValueError("a schedule ticker names the environment it runs in")
        self.scope_ids = tuple(self.scope_ids)

    async def tick(self, *, deploy: str | None = None) -> ScheduleTick:
        """Settle, suspend, record and launch whatever is due, in every scope of the environment.

        :param deploy: The build now serving, when the host calls this because a new one is: each ``deploy`` schedule
            is due once for each distinct value. ``None`` ticks the ``daily`` schedules, settles every schedule, and
            ticks again a deploy whose own tick failed before its slot was decided, so a host names each deploy once.
        :return: What the tick did. A scope whose schedules could not be read is in its ``unread``, and handed to
            the outcome sink, and the other scopes are still ticked; a schedule whose tick failed is logged, and the
            others are still ticked. Neither reaches the caller, so a host's trigger loop never stops on one.
        :raises ValueError: ``deploy`` is blank.
        """
        if deploy is not None and not deploy.strip():
            raise ValueError("a deploy is named by a non-blank build identity")
        report = ScheduleTick()
        async with self._serial:
            for scope_id in self.scope_ids:
                due = deploy if deploy is not None else self._owed.get((scope_id, None))
                try:
                    schedules = await _off(self.host, self.host.eval_host.storage.query_schedules, scope_id)
                except Exception as unread:  # prawduct:ok-broad-except — one scope failing must not stop the rest
                    contain(
                        unread,
                        log=log,
                        what=f"eval.schedule tick could not read the schedules of scope_id={scope_id}; the other "
                        "scopes are still ticked, and this one again at the next tick",
                        level="error",
                    )
                    report.unread.append(scope_id)
                    self._owe(scope_id, None, due)
                    await self._deliver(
                        ScheduleOutcome(
                            scope_id=scope_id,
                            outcome="unread",
                            reason=f"the schedules of scope {scope_id} could not be read "
                            f"({type(unread).__name__}: {unread}), so none of them was ticked; the next tick reads "
                            "them again",
                        )
                    )
                    continue
                self._owe(scope_id, None, None)
                for schedule in schedules:
                    if schedule.declaration.environment != self.environment:
                        continue
                    deployed = due if due is not None else self._owed.get((scope_id, schedule.id))
                    try:
                        await self._tick_schedule(schedule, scope_id, deployed, report)
                    except (
                        Exception
                    ) as failed:  # prawduct:ok-broad-except — one schedule's failure must not stop the rest
                        contain(
                            failed,
                            log=log,
                            what=f"eval.schedule tick of schedule={schedule.id} scope_id={scope_id} failed; the next "
                            "schedule is still ticked, and this one again at the next tick",
                            level="error",
                        )
                        self._owe(scope_id, schedule.id, deployed)
                    else:
                        self._owe(scope_id, schedule.id, None)
        return report

    def _owe(self, scope_id: str, schedule_id: str | None, deploy: str | None) -> None:
        """Hold ``deploy`` for the next tick of a schedule (of every schedule in the scope, for None), or let go of the
        one held, for None."""
        key = (scope_id, schedule_id)
        if self._owed.get(key) == deploy:
            return
        held = {owed: build for owed, build in self._owed.items() if owed != key}
        self._owed = MappingProxyType(held if deploy is None else {**held, key: deploy})

    # --- one schedule ---------------------------------------------------------------------------------------------

    async def _tick_schedule(
        self, schedule: EvalSchedule, scope_id: str, deploy: str | None, report: ScheduleTick
    ) -> None:
        storage = self.host.eval_host.storage
        now = await _off(self.host, storage.store_time)
        recent = await _off(
            self.host, storage.query_schedule_fires, scope_id, schedule_id=schedule.id, latest=_RECENT_SLOTS
        )
        for fire in recent:
            if fire.state != "settled":
                settled = await self._settle(schedule, fire, now)
                if settled is not None:
                    report.settled.append(settled)
        recent = await _off(
            self.host, storage.query_schedule_fires, scope_id, schedule_id=schedule.id, latest=_RECENT_SLOTS
        )
        schedule = await self._suspended_if_stuck(schedule, recent, report)
        if schedule.paused or schedule.suspended is not None:
            return
        kind: CadenceKind = schedule.declaration.cadence.kind
        latest: tuple[str, datetime] | None
        unrecorded: list[tuple[str, datetime]] = []
        if kind == "daily":
            days = [
                date.fromisoformat(fire.slot.removeprefix("daily:"))
                for fire in recent
                if fire.slot.startswith("daily:")
            ]
            last_day = max(days, default=None)
            missed, latest = _daily_slots(schedule, last_day, now)
            if last_day is None and len(missed) > 1:
                # The store shows no slot of a schedule active for more than a day before its latest due one: its
                # records were reset, or never written. Which of those days launched is unknown, so none is recorded
                # missed, and one outcome says so once its latest slot is decided.
                unrecorded = missed
                missed = []
            for slot, due_at in missed:
                await self._decide(
                    schedule, slot, due_at, now, report, outcome="missed", reason="no tick came while it was due"
                )
        else:
            latest = (f"deploy:{deploy}", now) if deploy is not None else None
        if latest is None:
            return
        slot, due_at = latest
        decided, _ = await _off(self.host, storage.load_schedule_fire_with_etag, f"{schedule.id}:{slot}", scope_id)
        if decided is not None:
            return
        if unfinished := [fire for fire in recent if fire.state != "settled"]:
            await self._decide(
                schedule,
                slot,
                due_at,
                now,
                report,
                outcome="skipped",
                reason=f"still running: its previous slot {unfinished[0].slot} has not finished",
            )
        else:
            await self._launch(schedule, slot, due_at, now, report)
        if unrecorded and any(fire.id == f"{schedule.id}:{slot}" for fire in report.decided):
            await self._deliver(
                ScheduleOutcome(
                    scope_id=scope_id,
                    schedule_id=schedule.id,
                    schedule_name=schedule.declaration.name,
                    schedule_version=schedule.version,
                    outcome="records_reset",
                    reason=f"no slot record of this schedule is stored for the {len(unrecorded)} days from "
                    f"{unrecorded[0][0].removeprefix('daily:')} to {unrecorded[-1][0].removeprefix('daily:')}, "
                    f"though it was active from {schedule.active_since}: its records were reset or never written, "
                    f"so those days are recorded neither missed nor launched; it is decided again from {slot}",
                )
            )

    async def _decide(
        self,
        schedule: EvalSchedule,
        slot: str,
        due_at: datetime,
        now: datetime,
        report: ScheduleTick,
        *,
        outcome: FireOutcome,
        reason: str,
    ) -> None:
        """Decide a slot that launches nothing (a miss or a skip): created settled, and handed on by its creator."""
        fire = self._fire(schedule, slot, due_at, now, state="settled").model_copy(
            update={"outcome": outcome, "reason": reason, "settled_at": now.isoformat()}
        )
        try:
            await _off(self.host, self.host.eval_host.storage.save_schedule_fire, fire, create_only=True)
        except ConflictError:
            # The protocol, not a failure: another tick decided the slot first, and hands its outcome on.
            log.debug("eval.schedule slot=%s of schedule=%s was decided by another tick", fire.id, schedule.id)
            return
        report.decided.append(fire)
        await self._hand_on(schedule, fire)

    def _fire(
        self,
        schedule: EvalSchedule,
        slot: str,
        due_at: datetime,
        now: datetime,
        *,
        state: FireState,
    ) -> EvalScheduleFire:
        return EvalScheduleFire(
            id=f"{schedule.id}:{slot}",
            scope_id=schedule.scope_id,
            schedule_id=schedule.id,
            schedule_version=schedule.version,
            slot=slot,
            due_at=due_at.isoformat(),
            decided_at=now.isoformat(),
            day=now.astimezone(UTC).date().isoformat(),
            state=state,
        )

    async def _launch(
        self, schedule: EvalSchedule, slot: str, due_at: datetime, now: datetime, report: ScheduleTick
    ) -> None:
        """Claim the slot, refuse it if a figure or the day's cap would, else launch it."""
        storage = self.host.eval_host.storage
        launch = schedule.declaration.launch
        # The launch's id is minted and recorded with the claim, before anything launches: a launch whose
        # "launched" write never lands is still found by its slot, so its runs hold the day's cap and its outcome
        # is settled from them, never as a launch that never started.
        claimed = self._fire(schedule, slot, due_at, now, state="claimed").model_copy(
            update={
                "reserved_usd": launch.max_cost_usd * max(1, len(launch.models)),
                "launch_id": str(self.host.launch.ids()),
            }
        )
        try:
            await _off(self.host, storage.save_schedule_fire, claimed, create_only=True)
        except ConflictError:
            # The protocol, not a failure: another tick claimed the slot first, and launches it.
            log.debug("eval.schedule slot=%s of schedule=%s was claimed by another tick", claimed.id, schedule.id)
            return
        report.decided.append(claimed)
        refusal = await self._refusal(schedule)
        stamp = ScheduleStamp(schedule_id=schedule.id, version=schedule.version, fire_id=claimed.id)
        started: JobsStarted | None = None
        if refusal is None:
            try:
                started = await self.launcher(
                    self.host,
                    _launch_arguments(schedule, "monitoring"),
                    schedule.scope_id,
                    schedule=stamp,
                    launch_id=claimed.launch_id,
                )
            except (ValidationFailedError, AdmissionRefusedError, NotFoundError) as refused:
                refusal = str(refused)
        fire, etag = await _off(self.host, storage.load_schedule_fire_with_etag, claimed.id, schedule.scope_id)
        assert fire is not None, "the slot this tick claimed is stored"
        if started is not None:
            await _off(
                self.host, storage.save_schedule_fire, fire.model_copy(update={"state": "launched"}), if_match=etag
            )
            log.info("eval.schedule launched schedule=%s slot=%s launch=%s", schedule.id, slot, fire.launch_id)
            return
        assert refusal is not None
        refused_fire = fire.model_copy(
            update={
                "state": "settled",
                "outcome": "refused",
                "reason": refusal,
                "settled_at": now.isoformat(),
                "launch_id": None,
            }
        )
        await _off(self.host, storage.save_schedule_fire, refused_fire, if_match=etag)
        await self._hand_on(schedule, refused_fire)
        recent = await _off(
            self.host, storage.query_schedule_fires, schedule.scope_id, schedule_id=schedule.id, latest=_RECENT_SLOTS
        )
        await self._suspended_if_stuck(schedule, recent, report)

    async def _refusal(self, schedule: EvalSchedule) -> str | None:
        """Why the schedule's launch is refused before the launch door is asked, or None: a figure, or the day's cap."""
        settings = self.host.launch.settings()
        try:
            cases = await _off(self.host, _case_count, self.host, schedule.declaration, schedule.scope_id)
        except ValidationFailedError as refused:
            return str(refused)
        if refusals := _figure_refusals(settings, schedule.declaration, cases):
            return "; ".join(refusals)
        cap = settings.monitoring_day_cap_usd
        assert cap is not None, "a figure refusal names a missing day cap"
        held, now_day = await _off(self.host, self._day_spend)
        if held > cap + 1e-12:
            # The held spend at a ledger's four decimals, so a total just past the cap never reads as the cap itself.
            forms = PageForms.off_page()
            return (
                f"the day's monitoring spend would reach {forms.money_ledger(held).text} with this launch's runs at "
                f"their full caps, past the day cap of {forms.money_total(cap).text} "
                f"({settings.name_of('monitoring_day_cap_usd')}) for {now_day} (UTC): the day's "
                "recorded spend, every unfinished scheduled run at its full cap, and this launch"
            )
        return None

    def _day_spend(self) -> tuple[float, str]:
        """The UTC day's scheduled spend over every scope of the environment, this tick's claim included.

        Every slot decided today counts, and so does every slot still unfinished from an earlier day, at its full cap:
        a run launched before midnight and running past it holds the cap it may still spend.
        """
        storage = self.host.eval_host.storage
        day = storage.store_time().astimezone(UTC).date().isoformat()
        held = 0.0
        for scope_id in self.scope_ids:
            fires = {fire.id: fire for fire in storage.query_schedule_fires(scope_id, day=day)}
            for fire in storage.query_schedule_fires(scope_id, states=("claimed", "launched")):
                fires.setdefault(fire.id, fire)
            held += sum(self._fire_spend(fire, scope_id, earlier=fire.day != day) for fire in fires.values())
        return held, day

    def _fire_spend(self, fire: EvalScheduleFire, scope_id: str, *, earlier: bool) -> float:
        """What one slot holds of the day: its runs' recorded spend once they end, their full caps until then.

        A slot decided on an earlier day holds only its unfinished runs' caps: what its ended runs spent was that day's.
        """
        if fire.outcome in ("refused", "skipped", "missed"):
            return 0.0
        if fire.state == "claimed" or (fire.state == "launched" and fire.launch_id is None):
            return fire.reserved_usd
        storage = self.host.eval_host.storage
        run_ids = fire.run_ids
        if fire.state == "launched" and fire.launch_id is not None:
            run_ids = storage.launch_group_run_ids(fire.launch_id, scope_id)
            if not run_ids:
                return fire.reserved_usd
        held = 0.0
        for run in storage.load_eval_runs(run_ids, scope_id):
            if run.status in TERMINAL_RUN_STATUSES:
                held += 0.0 if earlier else _run_spend(self.host, run.id, scope_id)[0]
            else:
                held += run.max_cost_usd if run.max_cost_usd is not None else fire.reserved_usd
        return held

    async def _settle(self, schedule: EvalSchedule, fire: EvalScheduleFire, now: datetime) -> EvalScheduleFire | None:
        """Settle an unfinished slot whose launch has ended (or whose claim lapsed), and hand its outcome on."""
        storage = self.host.eval_host.storage
        scope_id = fire.scope_id
        outcome: FireOutcome
        reason: str | None
        run_ids: list[str] = []
        if fire.state == "claimed" and (
            (now - datetime.fromisoformat(fire.decided_at)).total_seconds() < self.claim_timeout_s
        ):
            return None
        if fire.launch_id is None or (fire.state == "claimed" and not await self._launch_started(fire)):
            outcome, reason = "lost", _CLAIM_LAPSED
        else:
            status = await job_poll(self.host, launch_job_id(fire.launch_id), scope_id)
            if not status.done:
                if fire.state == "claimed":
                    await self._launched_after_all(schedule, fire)
                return None
            run_ids = list(status.run_ids)
            runs = await _off(self.host, storage.load_eval_runs, run_ids, scope_id)
            by_id = {run.id: run for run in runs}
            ordered = [by_id[run_id] for run_id in run_ids if run_id in by_id]
            if ordered and len(ordered) == len(run_ids):
                outcome, reason = _ended_outcome(ordered)
            elif status.state == "completed":
                outcome, reason = "lost", "the launch's runs are no longer stored"
            else:
                state_outcomes: dict[str, FireOutcome] = {
                    "lost": "lost",
                    "cancelled": "cancelled",
                    "stopped": "timed_out",
                }
                outcome = state_outcomes.get(status.state, "failed")
                reason = f"the launch ended {status.state}" + (f": {status.detail}" if status.detail else "")
        current, etag = await _off(self.host, storage.load_schedule_fire_with_etag, fire.id, scope_id)
        if current is None or current.state == "settled":
            return None
        settled = current.model_copy(
            update={
                "state": "settled",
                "outcome": outcome,
                "reason": reason,
                "run_ids": run_ids,
                "settled_at": now.isoformat(),
            }
        )
        previous: EvalScheduleFire | None = None
        if outcome == "completed":
            previous = await self._previous_completed(schedule, settled)
            settled = settled.model_copy(update={"boundary": await self._boundary(previous, settled)})
        try:
            await _off(self.host, storage.save_schedule_fire, settled, if_match=etag)
        except ConflictError:
            # The protocol, not a failure: another tick settled the slot first, and hands its outcome on.
            log.debug("eval.schedule slot=%s of schedule=%s was settled by another tick", fire.id, schedule.id)
            return None
        if outcome != "completed":
            await self._hand_on(schedule, settled)
        elif settled.boundary:
            delivered = await self._deliver(
                ScheduleOutcome(
                    scope_id=scope_id,
                    schedule_id=schedule.id,
                    schedule_name=schedule.declaration.name,
                    schedule_version=settled.schedule_version,
                    slot=settled.slot,
                    outcome="boundary",
                    reason=f"since the schedule's previous completed run, {', '.join(settled.boundary)} moved: no "
                    "regression is read across it, and this run starts the series again",
                    launch_id=settled.launch_id,
                    run_ids=settled.run_ids,
                )
            )
            await self._mark_reported(settled, delivered)
        elif previous is not None:
            await self._watch(schedule, settled, previous)
        if outcome == "completed":
            await self._read_bars(schedule, settled)
        return settled

    async def _previous_completed(self, schedule: EvalSchedule, fire: EvalScheduleFire) -> EvalScheduleFire | None:
        """The schedule's completed slot due before ``fire``, the latest of them: what its runs are compared with."""
        recent = await _off(
            self.host,
            self.host.eval_host.storage.query_schedule_fires,
            fire.scope_id,
            schedule_id=schedule.id,
            latest=_RECENT_SLOTS,
        )
        return next(
            (
                other
                for other in recent
                if other.outcome == "completed" and other.id != fire.id and other.due_at < fire.due_at
            ),
            None,
        )

    async def _launch_started(self, fire: EvalScheduleFire) -> bool:
        """Whether the launch a claimed slot recorded the id of was started: its record is stored."""
        assert fire.launch_id is not None
        launch, _ = await _off(
            self.host, self.host.eval_host.storage.load_job_record, EvalLaunch, fire.launch_id, fire.scope_id
        )
        return launch is not None

    async def _launched_after_all(self, schedule: EvalSchedule, fire: EvalScheduleFire) -> None:
        """Move a claimed slot whose launch started, and is still running, on to ``launched``: the write its launching
        tick never landed."""
        storage = self.host.eval_host.storage
        current, etag = await _off(self.host, storage.load_schedule_fire_with_etag, fire.id, fire.scope_id)
        if current is None or current.state != "claimed":
            return
        try:
            await _off(
                self.host, storage.save_schedule_fire, current.model_copy(update={"state": "launched"}), if_match=etag
            )
        except ConflictError:
            # The protocol, not a failure: another tick moved the slot first.
            log.debug("eval.schedule slot=%s of schedule=%s was moved by another tick", fire.id, schedule.id)
            return
        log.warning(
            "eval.schedule slot=%s of schedule=%s was claimed and its launch=%s started, but its launch was never "
            "recorded on it: recorded now, so its runs hold the day's cap and its outcome is settled from them",
            fire.id,
            schedule.id,
            fire.launch_id,
        )

    async def _boundary(self, previous: EvalScheduleFire | None, fire: EvalScheduleFire) -> list[str]:
        """The pinned inputs that moved since the schedule's previous completed slot, by name; empty when none did."""
        storage = self.host.eval_host.storage
        if previous is None:
            return []
        before = await _off(self.host, storage.load_eval_runs, previous.run_ids, fire.scope_id)
        after = await _off(self.host, storage.load_eval_runs, fire.run_ids, fire.scope_id)
        moved: list[str] = []
        if sorted(run.candidate_model for run in before) != sorted(run.candidate_model for run in after):
            moved.append("candidate_model")
        by_model = {run.candidate_model: run for run in before}
        for run in after:
            if (prior := by_model.get(run.candidate_model)) is None:
                continue
            was, now = _pinned(prior), _pinned(run)
            moved.extend(name for name in _PINNED_INPUTS if was[name] != now[name] and name not in moved)
        return moved

    async def _watch(self, schedule: EvalSchedule, fire: EvalScheduleFire, previous: EvalScheduleFire) -> None:
        """Check each completed run of the slot on the schedule's watched measures against the schedule's previous
        completed slot's runs, never another launch's, hand on each regression, and hand on every watched measure that
        was not checked as one ``unwatched`` outcome.

        Each group of measures held to one pair of figures is checked on its own: a group whose watch cannot be built
        or whose check fails is named, and every other group is still checked. The slot is settled before this runs,
        and a settled slot is never checked again, so a measure not checked here is not checked for this slot at all,
        and the outcome says so.
        """
        stated: ScheduleWatch = schedule.declaration.watch
        if self.regressions is None:
            return
        unchecked: list[UncheckedMeasure] = []
        try:
            rubric = await _off(self.host, _template_rubric, self.host, schedule.declaration, fire.scope_id)
        except StorageError as unread:
            # Without the rubric a watched dimension's group cannot be built and is named below; every other group is
            # still checked. The slot is settled, so nothing here may promise a retry.
            log.error(
                "eval.schedule watch of schedule=%s slot=%s could not read its template's rubric (%s: %s); a watched "
                "rubric dimension is not checked for this slot, and every other measure still is",
                schedule.id,
                fire.slot,
                type(unread).__name__,
                unread,
            )
            rubric = {}
        # Measures held to the same figures share one watch, so the judged results it tiers are read once for them all.
        for (absolute, relative), measures in stated.watched().items():
            watch = self._buildable_watch(measures, absolute, relative, rubric, schedule, fire, unchecked)
            if watch is None:
                continue
            for run_id in fire.run_ids:
                try:
                    reading: WatchReading = await watch.watch_run(run_id, fire.scope_id, against=previous.run_ids)
                except Exception as failed:  # prawduct:ok-broad-except — one group's failure must not stop the others
                    contain(
                        failed,
                        log=log,
                        what=f"eval.schedule watch of schedule={schedule.id} slot={fire.slot} run={run_id} failed on "
                        f"measures={list(watch.measures)}; the other measures are still checked, and these are not "
                        "checked for this slot",
                        level="error",
                    )
                    unchecked += [
                        UncheckedMeasure(
                            measure=measure,
                            run_id=run_id,
                            reason=f"checking it failed ({type(failed).__name__}: {failed}), and a settled slot is not "
                            "checked again",
                        )
                        for measure in watch.measures
                    ]
                    continue
                unchecked += reading.unchecked
        if unchecked:
            await self._deliver(
                ScheduleOutcome(
                    scope_id=fire.scope_id,
                    schedule_id=schedule.id,
                    schedule_name=schedule.declaration.name,
                    schedule_version=fire.schedule_version,
                    slot=fire.slot,
                    outcome="unwatched",
                    reason="not checked: "
                    + "; ".join(
                        f"{item.measure}{f' ({item.variant_key})' if item.variant_key else ''} on {item.run_id}: "
                        f"{item.reason}"
                        for item in unchecked
                    ),
                    launch_id=fire.launch_id,
                    run_ids=list(fire.run_ids),
                    unchecked=unchecked,
                )
            )

    async def _read_bars(self, schedule: EvalSchedule, fire: EvalScheduleFire) -> None:
        """Read the schedule's bars on its window ending at the completed slot ``fire``, and hand on one ``bars``
        outcome carrying each verdict its ``fail_on`` names and each bar it could not check; nothing where none is.

        The slot is settled before this runs and a settled slot is never read again, so a read that fails hands on
        a ``bars`` outcome saying no bar was read for this slot, rather than nothing.
        """
        stated = schedule.declaration.bars
        if self.outcomes is None or not stated.fail_on or stated.behavior is None:
            return
        try:
            reading: ScheduleBarReading = await _off(self.host, read_schedule_bars, self.host.eval_host, schedule, fire)
        except Exception as failed:  # prawduct:ok-broad-except — the slot is settled; its sink still hears why
            contain(
                failed,
                log=log,
                what=f"eval.schedule bars of schedule={schedule.id} slot={fire.slot} could not be read; no bar is "
                "read for this slot",
                level="error",
            )
            await self._deliver(
                ScheduleOutcome(
                    scope_id=fire.scope_id,
                    schedule_id=schedule.id,
                    schedule_name=schedule.declaration.name,
                    schedule_version=fire.schedule_version,
                    slot=fire.slot,
                    outcome="bars",
                    reason=f"no bar was read on this run: reading its window failed ({type(failed).__name__}: "
                    f"{failed}), and a settled slot is not read again",
                    launch_id=fire.launch_id,
                    run_ids=list(fire.run_ids),
                )
            )
            return
        if reading.unread is not None:
            await self._deliver(
                ScheduleOutcome(
                    scope_id=fire.scope_id,
                    schedule_id=schedule.id,
                    schedule_name=schedule.declaration.name,
                    schedule_version=fire.schedule_version,
                    slot=fire.slot,
                    outcome="bars",
                    reason=reading.unread,
                    launch_id=fire.launch_id,
                    run_ids=list(fire.run_ids),
                )
            )
            return
        delivered = reading.delivered(stated.fail_on)
        if not delivered:
            return
        await self._deliver(
            ScheduleOutcome(
                scope_id=fire.scope_id,
                schedule_id=schedule.id,
                schedule_name=schedule.declaration.name,
                schedule_version=fire.schedule_version,
                slot=fire.slot,
                outcome="bars",
                reason=f"over the window of {len(reading.window)} of {reading.size} completed runs since "
                f"{reading.start}: "
                + "; ".join(
                    f"{verdict.measure} ({verdict.variant_key}) "
                    f"{verdict.decision or (verdict.state.state if verdict.state else 'counted')}: {verdict.reason}"
                    for verdict in delivered
                ),
                launch_id=fire.launch_id,
                run_ids=list(fire.run_ids),
                bars=delivered,
            )
        )

    def _buildable_watch(
        self,
        measures: list[str],
        absolute: float,
        relative: float,
        rubric: dict[str, RubricScale],
        schedule: EvalSchedule,
        fire: EvalScheduleFire,
        unchecked: list[UncheckedMeasure],
    ) -> RegressionWatch | None:
        """The watch over every measure of one group that can be watched, each other measure named in ``unchecked``.

        A stored measure the host no longer declares, or a dimension whose template's rubric could not be read, cannot
        be watched; the write path refused it once, and the host or the store moved since. It costs only itself: the
        group's other measures are still watched at the group's figures.
        """
        assert self.regressions is not None, "_watch returns before any group when no regression sink is set"
        sink = self.regressions

        def built(named: list[str]) -> RegressionWatch:
            return RegressionWatch(
                host=self.host.eval_host,
                sink=sink,
                measures=named,
                min_absolute_change=absolute,
                min_relative_change=relative,
                rubric_dimensions=rubric,
            )

        # Each measure is checked for watchability on its own (building a watch reads nothing), so one that cannot be
        # watched is named and the rest are still watched together.
        watchable: list[str] = []
        for measure in measures:
            try:
                built([measure])
            except ValueError as unbuildable:
                why = f"its watch could not be built: {unbuildable}"
                log.error(
                    "eval.schedule watch of schedule=%s slot=%s cannot check measure=%s: %s",
                    schedule.id,
                    fire.slot,
                    measure,
                    why,
                )
                unchecked += [UncheckedMeasure(measure=measure, run_id=run_id, reason=why) for run_id in fire.run_ids]
                continue
            watchable.append(measure)
        return built(watchable) if watchable else None

    async def _suspended_if_stuck(
        self, schedule: EvalSchedule, recent: Sequence[EvalScheduleFire], report: ScheduleTick
    ) -> EvalSchedule:
        """Suspend the schedule when its latest outcomes since it became active are all other than completed."""
        if schedule.suspended is not None:
            return schedule
        run_of: list[EvalScheduleFire] = []
        for fire in recent:  # the latest due first
            if fire.decided_at < schedule.active_since or fire.state != "settled":
                continue
            if fire.outcome == "completed":
                break
            if fire.outcome in SUSPENDING_OUTCOMES:
                run_of.append(fire)
        needed = schedule.declaration.suspend_after
        if len(run_of) < needed:
            return schedule
        storage = self.host.eval_host.storage
        stored, etag = await _off(self.host, storage.load_schedule_with_etag, schedule.id, schedule.scope_id)
        if stored is None:
            return schedule
        if stored.suspended is not None or stored.paused:
            return stored
        now = (await _off(self.host, storage.store_time)).isoformat()
        outcomes = ", ".join(f"{fire.slot} {fire.outcome}" for fire in reversed(run_of[:needed]))
        reason = f"{needed} outcomes in a row other than completed ({outcomes})"
        suspended = stored.model_copy(
            update={"suspended": ScheduleSuspension(at=now, reason=reason), "updated_at": now}
        )
        try:
            await _off(self.host, storage.save_schedule, suspended, if_match=etag)
        except ConflictError:
            again, _ = await _off(self.host, storage.load_schedule_with_etag, schedule.id, schedule.scope_id)
            return again if again is not None else schedule
        report.suspended.append(schedule.id)
        log.warning("eval.schedule suspended schedule=%s: %s", schedule.id, reason)
        await self._deliver(
            ScheduleOutcome(
                scope_id=schedule.scope_id,
                schedule_id=schedule.id,
                schedule_name=schedule.declaration.name,
                schedule_version=suspended.version,
                outcome="suspended",
                reason=f"suspended after {reason}; it launches nothing until it is resumed (schedule_resume)",
            )
        )
        return suspended

    # --- handing on -----------------------------------------------------------------------------------------------

    async def _hand_on(self, schedule: EvalSchedule, fire: EvalScheduleFire) -> None:
        """Hand a settled slot's outcome other than completed to the host's sink, then mark it handed on."""
        assert fire.outcome is not None and fire.outcome != "completed"
        delivered = await self._deliver(
            ScheduleOutcome(
                scope_id=fire.scope_id,
                schedule_id=schedule.id,
                schedule_name=schedule.declaration.name,
                schedule_version=fire.schedule_version,
                slot=fire.slot,
                outcome=fire.outcome,
                reason=fire.reason or fire.outcome,
                launch_id=fire.launch_id,
                run_ids=list(fire.run_ids),
            )
        )
        await self._mark_reported(fire, delivered)

    async def _mark_reported(self, fire: EvalScheduleFire, delivered: bool) -> None:
        """Record on the slot that its outcome reached the host's sink."""
        if delivered:
            await _off(
                self.host,
                self.host.eval_host.storage.merge_job_record_fields,
                fire.id,
                fire.scope_id,
                {"reported": True},
            )

    async def _deliver(self, outcome: ScheduleOutcome) -> bool:
        """Hand one outcome to the sink; a sink that raises is logged, and changes nothing else.

        :return: Whether a sink took it.
        """
        log.info(
            "eval.schedule outcome schedule=%s slot=%s outcome=%s: %s",
            outcome.schedule_id,
            outcome.slot,
            outcome.outcome,
            outcome.reason,
        )
        if self.outcomes is None:
            return False
        try:
            await self.outcomes(outcome)
        except (
            Exception
        ) as undelivered:  # prawduct:ok-broad-except — a sink's failure must not reach a record or the next outcome
            contain(
                undelivered,
                log=log,
                what=f"eval.schedule sink failed delivering schedule={outcome.schedule_id} slot={outcome.slot} "
                f"outcome={outcome.outcome}; the record stands and the next outcome is still delivered",
                level="error",
            )
            return False
        return True


__all__ = [
    "ScheduleOutcome",
    "ScheduleOutcomeKind",
    "ScheduleSink",
    "ScheduleTick",
    "ScheduleTicker",
    "SpendByMode",
    "UnitsSpent",
    "schedule_create",
    "schedule_fires",
    "schedule_pause",
    "schedule_resume",
    "schedule_run_now",
    "schedule_update",
    "schedules_list",
    "spend_by_mode",
]
