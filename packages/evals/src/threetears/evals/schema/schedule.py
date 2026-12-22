"""A schedule: one stored, versioned launch a host's trigger re-runs unattended, and each tick's record of what it did.

**The declaration** (:class:`EvalSchedule`, durable) is what a person authored: one launch (:class:`ScheduledLaunch`)
over a pinned case-set version, its per-run caps, its cadence (:class:`ScheduleCadence`), the environment it may run
in, how many outcomes in a row other than ``completed`` suspend it, the measures a completed run is checked on
(:class:`ScheduleWatch`), and the bar verdicts that fail a completed run (:class:`ScheduleBars`). An edit mints the
next version; every run it launches records the schedule and the version
(:class:`~threetears.evals.schema.ScheduleStamp`).

**Each slot's record** (:class:`EvalScheduleFire`, kept) is what one tick decided for one due slot of one schedule:
launched, skipped because the last launch was still running, refused at admission, or missed because no tick came
while it was due; and, once its launch ended, how. Its id is the schedule's and the slot's, and it is written
create-only, so of any number of processes ticking at once exactly one decides each slot, and a restart neither
decides a slot twice nor leaves one undecided (:mod:`threetears.evals.ops.schedules`).
"""

from __future__ import annotations

import math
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

#: The bar verdicts a schedule may declare fail a completed slot (:attr:`ScheduleBars.fail_on`), in the order a
#: refusal names them: a bar its window's interval misses (``missed``), and one its interval straddles
#: (``undecided-bar``).
SCHEDULE_BAR_GATES: Final[tuple[str, ...]] = ("missed", "undecided-bar")

#: The runs a schedule's bar is read on at one repeat of each case, where it states no window: about 80% power to
#: catch a 15-point drop from a pass rate of 0.8 on ten frozen cases, missing a steady behaviour under 5% of the time,
#: against a bar seeded from a window of as many runs (``tests/test_schedule_bars.py`` pins it by seeded simulation).
_DEFAULT_BAR_WINDOW: Final = 14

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
        if (defect := self.defect()) is not None:
            raise ValueError(defect)
        return self

    def defect(self) -> str | None:
        """Why this cadence could not be read back, or None: a daily one without a valid time or zone, a deploy one
        with a time.

        The validator states it when a cadence is built, and a schedule's write path asks it again, because
        ``model_copy`` runs no validator and a stored cadence the read refuses leaves its scope unticked.
        """
        if self.kind == "daily":
            if self.at is None or _LOCAL_TIME.match(self.at) is None:
                return f"a daily cadence names the local time it is due at as HH:MM, not {self.at!r}"
            try:
                ZoneInfo(self.time_zone)
            except ZoneInfoNotFoundError, ValueError:
                return f"a daily cadence's time_zone is an IANA zone, not {self.time_zone!r}"
        elif self.at is not None:
            return "a deploy cadence is due at each deploy, so it names no time"
        return None


class MeasureThreshold(EvalDocumentModel, CoreShapeModel):
    """The smallest move of one measure that counts, in that measure's own terms. Both bounds must be passed."""

    min_absolute_change: float = Field(default=0.0, ge=0.0, description="The smallest move counted, in its unit.")
    min_relative_change: float = Field(default=0.0, ge=0.0, description="The smallest move counted, as a fraction.")


class ScheduleWatch(EvalDocumentModel, CoreShapeModel):
    """The measures a completed scheduled run is checked on against the schedule's previous runs, and the smallest move
    of each that counts: what :class:`~threetears.evals.ops.RegressionWatch` is built with for each completed run.

    Measures share no unit (a score, dollars, milliseconds). The measures in ``measures`` share the one pair of figures
    beside them; each measure in ``thresholds`` is checked at figures of its own. A measure goes in one of them, so a
    build from before ``thresholds`` checks ``measures`` as they are meant and the others not at all. That is held
    where a schedule is written (``schedule_create``, ``schedule_update``), never where a stored one is read: a build
    from before ``thresholds`` keeps the field without knowing it and can add one of its measures to ``measures``.
    """

    measures: list[str] = Field(
        default_factory=list, description="Measures to check at the pair below; empty checks none at it."
    )
    min_absolute_change: float = Field(default=0.0, ge=0.0, description="The smallest move counted, in its unit.")
    min_relative_change: float = Field(default=0.0, ge=0.0, description="The smallest move counted, as a fraction.")
    thresholds: dict[str, MeasureThreshold] = Field(
        default_factory=dict,
        description="Further measures to check, each at its own figures, by measure name; none is in `measures`.",
    )

    def watched(self) -> dict[tuple[float, float], list[str]]:
        """Every measure checked, by the absolute and relative figures it is checked at. A stored measure in both
        ``measures`` and ``thresholds`` is checked at the pair, as a build from before ``thresholds`` checks it."""
        held: dict[tuple[float, float], list[str]] = {}
        if self.measures:
            held[(self.min_absolute_change, self.min_relative_change)] = list(self.measures)
        for measure, own in self.thresholds.items():
            if measure in self.measures:
                continue
            held.setdefault((own.min_absolute_change, own.min_relative_change), []).append(measure)
        return held


class ScheduleBars(EvalDocumentModel, CoreShapeModel):
    """The bars a completed scheduled run is held to, and which of their verdicts fail it.

    The bars are the host's registered ones for ``behavior`` (:class:`~threetears.evals.kernel.host.BarRegistry`): a
    template names no behaviour, so the schedule names the one its runs are held to. Each completed slot reads every
    such bar over the schedule's window, its latest completed runs since its latest boundary, on the cases its case
    set froze (:mod:`threetears.evals.ops.schedule_bars`), and hands each verdict ``fail_on`` names to the host's
    sink. An empty ``fail_on`` reads no bar.

    Its figures are held where a schedule is written (``schedule_create``, ``schedule_update``), never where a stored
    one is read: a token this build does not know, a window under 2, a blank ``behavior``, a ``fail_on`` with no
    ``behavior``, or one whose behaviour has no registered bar is refused there, since one unreadable schedule leaves its
    whole scope unticked.
    """

    fail_on: list[str] = Field(
        default_factory=list,
        description="The verdicts that fail a completed run: `missed` (the window's interval is wholly on the bar's "
        "bad side) and `undecided-bar` (it straddles the bar). Empty reads no bar.",
    )
    behavior: str | None = Field(
        default=None,
        description="The behaviour whose registered bars the runs are held to; required when `fail_on` names a "
        "verdict.",
    )
    window: int | None = Field(
        default=None,
        description="How many of the schedule's completed runs are pooled, at least 2; None pools "
        f"ceil({_DEFAULT_BAR_WINDOW} / launch.k_runs).",
    )

    def window_for(self, k_runs: int) -> int:
        """How many completed runs the window pools for a launch repeating each case ``k_runs`` times.

        :param k_runs: The launch's repeats of each case.
        :return: ``window`` where stated, else ``ceil(14 / k_runs)``, never under 2, a stored ``window`` included.
        """
        stated = self.window if self.window is not None else math.ceil(_DEFAULT_BAR_WINDOW / k_runs)
        return max(2, stated)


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
    bars: ScheduleBars = Field(default_factory=ScheduleBars)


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
        description="When it last began to launch: its creation, its last resume, or its last change of "
        "cadence. A slot due before it is never missed, and an outcome before it never counts toward a suspension.",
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
    "SCHEDULE_BAR_GATES",
    "SUSPENDING_OUTCOMES",
    "CadenceKind",
    "EvalSchedule",
    "EvalScheduleFire",
    "FireOutcome",
    "FireState",
    "ScheduleBars",
    "ScheduleCadence",
    "ScheduleDeclaration",
    "ScheduleSuspension",
    "MeasureThreshold",
    "ScheduleWatch",
    "ScheduledLaunch",
    "schedule_doc_id",
]
