"""A schedule: one stored, versioned launch a host's trigger re-runs unattended, and each tick's record of what it did.

**The declaration** (:class:`EvalSchedule`, durable) is what a person authored: one launch (:class:`ScheduledLaunch`)
over a pinned case-set version, its per-run caps, its cadence (:class:`ScheduleCadence`), the environment it may run
in, how many outcomes in a row other than ``completed`` suspend it, and the measures a completed run is checked on
(:class:`ScheduleWatch`). An edit mints the next version; every run it launches records the schedule and the version
(:class:`~threetears.evals.schema.ScheduleStamp`).

**Each slot's record** (:class:`EvalScheduleFire`, kept) is what one tick decided for one due slot of one schedule:
launched, skipped because the last launch was still running, refused at admission, or missed because no tick came
while it was due; and, once its launch ended, how. Its id is the schedule's and the slot's, and it is written
create-only, so of any number of processes ticking at once exactly one decides each slot, and a restart neither
decides a slot twice nor leaves one undecided (:mod:`threetears.evals.ops.schedules`).
"""

from __future__ import annotations

import re
from typing import Any, Final, Literal, Self
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from threetears.evals.schema.base import CoreShapeModel, DurableDocumentModel, EvalDocumentModel, CoreDocumentModel
from threetears.evals.schema.models import (
    ApparatusSettingValue,
    ArmSchedule,
    CoreSchemaVersion,
    DurableSchemaVersion,
    SpendMode,
)
from threetears.evals.schema.versioning import CORE_SCHEMA_VERSION, DURABLE_SCHEMA_VERSION

#: When a schedule is due: once a day at a local time (``daily``), or once for each deploy its host's trigger names
#: (``deploy``).
CadenceKind = Literal["daily", "deploy"]

#: What one tick decided for one slot, and how its launch ended:
#:
#: - ``completed`` — its launch ended with every run completed.
#: - ``failed``, ``cancelled``, ``budget_stopped``, ``exhausted`` — a run of its launch ended so (the first that did not
#:   complete, in arm order), or the launch itself failed or was cancelled before its runs started.
#: - ``lost`` — a run of its launch, or the launch, was written lost (its process stopped), or the slot was claimed by a
#:   process that stopped before it launched anything.
#: - ``timed_out`` — the launch's preparation outran its budget.
#: - ``refused`` — admission refused it before anything was spent: a monitoring figure, the day's cap, or the engine's
#:   own launch refusals.
#: - ``skipped`` — the schedule's previous launch was still unfinished, so nothing launched (no overlap).
#: - ``missed`` — no tick came while the slot was due, so nothing launched; a later slot is never a catch-up for it.
FireOutcome = Literal[
    "completed",
    "failed",
    "lost",
    "cancelled",
    "budget_stopped",
    "exhausted",
    "timed_out",
    "refused",
    "skipped",
    "missed",
]

#: Where a slot's record stands: ``claimed`` (a tick won the slot and is launching), ``launched`` (its launch started)
#: and ``settled`` (its outcome is recorded, and never changes again).
FireState = Literal["claimed", "launched", "settled"]

#: The outcomes that count toward a schedule's suspension: every launch that did not complete, and every refusal. A
#: skip and a miss launched nothing, so they count toward nothing, and they do not break a run of failures either.
SUSPENDING_OUTCOMES: Final[frozenset[str]] = frozenset(
    {"failed", "lost", "cancelled", "budget_stopped", "exhausted", "timed_out", "refused"}
)

_LOCAL_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def schedule_doc_id(name: str) -> str:
    """The stored id of the schedule ``name``: one document per ``(scope, name)``, whatever its version.

    :param name: The schedule's name.
    :return: The id.
    """
    return f"schedule:{name}"


class ScheduledLaunch(EvalDocumentModel, CoreShapeModel):
    """The one launch a schedule makes: :class:`~threetears.evals.ops.LaunchArguments`' fields a fixed suite keeps.

    Its suite is a named case-set version, never cases generated at launch, so every run a schedule launches answers
    the same questions; and both per-run caps are stated, never inherited, so a host's later change to its own
    ceilings never moves what an unattended run may spend.
    """

    template_id: str = Field(min_length=1, description="A template's id, as templates_list names it.")
    subject_id: str = Field(min_length=1, description="The subject the runs measure, as the host names it.")
    models: list[str] = Field(
        default_factory=list, description="Candidate models, one arm and one run each; empty runs the kind's default."
    )
    k_runs: int = Field(default=1, ge=1, le=20, description="Repeats of every case.")
    case_set_name: str = Field(min_length=1, description="The case set the runs play, as case_sets_list names it.")
    case_set_version: int = Field(ge=1, description="Its version: pinned, so a new version of the set moves nothing.")
    max_cost_usd: float = Field(gt=0, allow_inf_nan=False, description="Each run's cost cap, in dollars.")
    max_metered_calls: int | None = Field(
        gt=0,
        description="Each run's metered-call ceiling; required, and None only on a host that declares no metered tools.",
    )
    judge_model: str | None = Field(default=None, description="The judge pin, where the kind is model-judged.")
    simulator_model: str | None = Field(default=None, description="The simulated user's pin, where the kind has one.")
    overlays: dict[str, Any] | None = Field(default=None, description="The knobs the launch turns on the kind.")
    apparatus_settings: dict[str, ApparatusSettingValue] | None = Field(
        default=None, description="Host-declared apparatus values the runs' rig is set up with."
    )
    cell_timeout_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    measure_latency: bool = Field(default=False, description="Declare latency under test.")
    arm_schedule: ArmSchedule | None = Field(default=None, description="How the arms share time.")

    @field_validator("models")
    @classmethod
    def _each_model_once(cls, models: list[str]) -> list[str]:
        """Refuse a model named twice: one arm each.

        :raises ValueError: A model repeats.
        """
        if len(set(models)) != len(models):
            raise ValueError("a scheduled launch names each model once: one arm each")
        return models


class ScheduleCadence(EvalDocumentModel, CoreShapeModel):
    """When a schedule is due.

    ``daily`` is due once each local day at ``at`` in ``time_zone``: its slot is the local date, so a daylight-saving
    change neither skips nor doubles a day. ``deploy`` is due once for each deploy its host's trigger names to the tick
    (``tick(deploy=...)``): its slot is the deploy, so a restart of the same build fires nothing.
    """

    kind: CadenceKind
    at: str | None = Field(
        default=None, description="For daily: the local time it is due at, as HH:MM (24-hour). None for deploy."
    )
    time_zone: str = Field(default="UTC", description="For daily: the IANA zone `at` is read in.")

    @model_validator(mode="after")
    def _a_time_for_daily_and_none_for_deploy(self) -> Self:
        """Refuse a daily cadence without a valid time or zone, and a deploy cadence with a time.

        :raises ValueError: As above.
        """
        if self.kind == "daily":
            if self.at is None or _LOCAL_TIME.match(self.at) is None:
                raise ValueError(f"a daily cadence names the local time it is due at as HH:MM, not {self.at!r}")
            try:
                ZoneInfo(self.time_zone)
            except (ZoneInfoNotFoundError, ValueError) as unknown:
                raise ValueError(f"a daily cadence's time_zone is an IANA zone, not {self.time_zone!r}") from unknown
        elif self.at is not None:
            raise ValueError("a deploy cadence is due at each deploy, so it names no time")
        return self


class MeasureThreshold(EvalDocumentModel, CoreShapeModel):
    """The smallest move of one watched measure that counts. A threshold left None takes the schedule-level default on
    :class:`ScheduleWatch`."""

    min_absolute_change: float | None = Field(
        default=None, ge=0.0, description="The smallest move counted, in the measure's unit; None takes the default."
    )
    min_relative_change: float | None = Field(
        default=None, ge=0.0, description="The smallest move counted, as a fraction; None takes the default."
    )


class ScheduleWatch(EvalDocumentModel, CoreShapeModel):
    """The measures a completed scheduled run is checked on against the schedule's previous runs, and the smallest move
    of each that counts: what :class:`~threetears.evals.ops.RegressionWatch` is built with for each measure.

    Measures share no unit (a score, dollars, milliseconds), so ``thresholds`` states a measure's own figures by name.
    A measure with no entry, or an entry leaving a threshold None, takes the schedule-level pair.
    """

    measures: list[str] = Field(default_factory=list, description="Measures to check; empty checks none.")
    min_absolute_change: float = Field(
        default=0.0, ge=0.0, description="Default for a measure stating none: the smallest move counted, in its unit."
    )
    min_relative_change: float = Field(
        default=0.0, ge=0.0, description="Default for a measure stating none: the smallest move, as a fraction."
    )
    thresholds: dict[str, MeasureThreshold] = Field(
        default_factory=dict, description="Each measure's own thresholds, by measure name; a key is one of `measures`."
    )

    @model_validator(mode="after")
    def _each_threshold_is_for_a_watched_measure(self) -> Self:
        """Refuse a threshold for a measure not watched. A measure named twice is refused where a schedule is written:
        a document stored before that rule still reads.

        :raises ValueError: A threshold names a measure the watch does not.
        """
        if unwatched := sorted(set(self.thresholds) - set(self.measures)):
            raise ValueError(f"thresholds are stated for measures the watch does not name: {unwatched}")
        return self

    def thresholds_of(self, measure: str) -> tuple[float, float]:
        """The absolute and relative thresholds ``measure`` is checked at: its own, else the defaults."""
        own = self.thresholds.get(measure, MeasureThreshold())
        absolute = self.min_absolute_change if own.min_absolute_change is None else own.min_absolute_change
        relative = self.min_relative_change if own.min_relative_change is None else own.min_relative_change
        return absolute, relative


class ScheduleSuspension(EvalDocumentModel, CoreShapeModel):
    """Why, and when, a schedule stopped itself."""

    at: str = Field(min_length=1, description="When it was suspended.")
    reason: str = Field(min_length=1, description="The outcomes in a row that suspended it.")


class ScheduleDeclaration(EvalDocumentModel, CoreShapeModel):
    """What a person declares of a schedule: everything but its version and state."""

    name: str = Field(min_length=1, max_length=120, description="Unique within its scope; the schedule's handle.")
    launch: ScheduledLaunch
    cadence: ScheduleCadence
    environment: str = Field(
        min_length=1, description="The environment it may run in: only a tick of that environment launches it."
    )
    suspend_after: int = Field(
        default=3, ge=1, description="Outcomes in a row other than completed (refusals included) that suspend it."
    )
    watch: ScheduleWatch = Field(default_factory=ScheduleWatch)


class EvalSchedule(DurableDocumentModel):
    """One schedule, as stored: its declaration at its current version, and whether it may launch.

    **Versioned.** An edit (:func:`~threetears.evals.ops.schedule_update`) mints ``version + 1`` with a conditional
    write, and every run a launch of it starts records the version it was launched at. **Its state is its own**:
    paused by an operator, or suspended by its tick after ``suspend_after`` outcomes in a row other than ``completed``;
    either launches nothing until resumed. When it is due is never stored here: it is read from its slots' records
    (:class:`EvalScheduleFire`), so no process's memory decides it.
    """

    id: str = Field(min_length=1, description="Derived from its name (`schedule_doc_id`).")
    doc_type: Literal["eval_schedule"] = "eval_schedule"
    schema_version: DurableSchemaVersion = DURABLE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)
    version: int = Field(ge=1, description="Minted from 1; each edit is the next.")
    declaration: ScheduleDeclaration
    spend_mode: Literal["monitoring"] = Field(
        default="monitoring", description="What its tick's launches spend for: a schedule monitors."
    )
    paused: bool = Field(default=False, description="Whether an operator paused it.")
    suspended: ScheduleSuspension | None = Field(
        default=None, description="Set when its tick suspended it; None while it may launch."
    )
    active_since: str = Field(
        min_length=1,
        description="When it last began to launch: its creation, or its last resume. A slot due before it is never "
        "missed, and an outcome before it never counts toward a suspension.",
    )
    created_by: str = Field(min_length=1)
    created_at: str = Field(min_length=1)
    updated_at: str = Field(min_length=1)

    @model_validator(mode="after")
    def _derived_id(self) -> Self:
        """Refuse an id other than the one its name derives.

        :raises ValueError: The id is not ``schedule_doc_id(declaration.name)``.
        """
        if self.id != schedule_doc_id(self.declaration.name):
            raise ValueError(f"a schedule's id is derived from its name: {schedule_doc_id(self.declaration.name)!r}")
        return self


class EvalScheduleFire(CoreDocumentModel):
    """What one tick decided for one due slot of one schedule, and how its launch ended.

    Written create-only under ``<schedule id>:<slot>``, so each slot is decided once however many processes tick, then
    moved forward with conditional writes (``claimed`` to ``launched`` to ``settled``) by whichever process reads it
    next. Once ``settled`` it never changes but for ``reported``, which the process that settled it sets once it has
    handed the outcome on.
    """

    id: str = Field(min_length=1)
    doc_type: Literal["eval_schedule_fire"] = "eval_schedule_fire"
    schema_version: CoreSchemaVersion = CORE_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)
    schedule_id: str = Field(min_length=1)
    schedule_version: int = Field(ge=1, description="The schedule's version when the slot was decided.")
    slot: str = Field(min_length=1, description="`daily:<local date>` or `deploy:<deploy>`.")
    due_at: str = Field(min_length=1, description="When the slot was due (a deploy's: when its tick came).")
    decided_at: str = Field(min_length=1, description="When a tick decided it.")
    day: str = Field(min_length=10, max_length=10, description="The UTC date it was decided on: the day cap's day.")
    spend_mode: SpendMode = "monitoring"
    state: FireState
    outcome: FireOutcome | None = Field(default=None, description="Set when settled.")
    reason: str | None = Field(default=None, description="Why it ended other than completed, in words.")
    launch_id: str | None = Field(
        default=None,
        description="Its launch (`EvalLaunch.id`): minted and recorded when the slot is claimed, before anything "
        "launches, so a launch whose `launched` write never landed is still found by it. None on a slot that "
        "launched nothing (a skip, a miss, a refusal).",
    )
    run_ids: list[str] = Field(default_factory=list, description="Its launch's runs, once settled.")
    reserved_usd: float = Field(
        default=0.0, ge=0.0, description="What it held of the day's cap while unfinished: its runs at their full caps."
    )
    boundary: list[str] = Field(
        default_factory=list,
        description="On a completed slot: the pinned inputs that moved since the schedule's previous completed slot, "
        "across which no regression is read. Empty where none moved.",
    )
    settled_at: str | None = None
    reported: bool = Field(default=False, description="Whether its outcome was handed to the host's sink.")


__all__ = [
    "SUSPENDING_OUTCOMES",
    "CadenceKind",
    "EvalSchedule",
    "EvalScheduleFire",
    "FireOutcome",
    "FireState",
    "ScheduleCadence",
    "ScheduleDeclaration",
    "ScheduleSuspension",
    "MeasureThreshold",
    "ScheduleWatch",
    "ScheduledLaunch",
    "schedule_doc_id",
]
