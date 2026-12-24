"""Bar verdicts on scheduled runs: each completed slot read against its behaviour's registered bars, over its window.

A schedule that states :class:`~threetears.evals.schema.ScheduleBars` holds its completed runs to the bars the host
registered for ``bars.behavior``. Each completed slot, after its boundary is decided, reads every such bar over the
schedule's **window**: its own completed slots since its latest boundary (the boundary slot starts it), the newest
``window`` of them, this one included (:meth:`~threetears.evals.schema.ScheduleBars.window_for`; 14 runs at one repeat
of each case, 5 at three). Each arm (``variant_key``) is read on its own.

**On the schedule's frozen cases.** Every pooled result is read as its own case, so a bar's interval is the
certified one with no case clustering: Wilson on a rate, the mean interval on a value
(:mod:`~threetears.evals.analysis.frozen_cases` says why that is valid for this question, and where it stops). The
bars are resolved and adjudicated by the bundle's own rules, so a schedule and a campaign read one bar alike.

**What each verdict comes to** (:class:`ScheduleBarVerdict`), in the package's shared words: a decision of
``cleared``, ``missed`` or ``undecided`` by the bar's three-valued rule; every one ``undecided`` while the window is
short of its size (so every window after a boundary, until it fills), saying how many of its runs it holds since when;
``no_data`` or ``no_interval``, not available, for a bar nothing or too little in the window carries; no decision,
set aside with why, for a judged bar whose judges are not calibrated (tiered as a campaign over the window's runs
tiers them, its judges' stored profiles included), and none, withheld, for an arm whose window is split on a coordinate
a campaign's cells keep apart. One :class:`~threetears.evals.ops.ScheduleOutcome` ``bars`` per slot hands on each verdict ``fail_on``
names (``undecided-bar`` covering ``undecided``, ``no_interval`` and ``no_data``, as a campaign's gate maps them),
and every one not counted (set aside, withheld, or not available); a slot whose only news is cleared delivers nothing, and a slot whose behaviour has
no bar a schedule reads (the host dropped its bars after the schedule was written) delivers one saying so.

**``missed`` is the gate; ``undecided`` is not.** A bar seeded from a window sits under the seeding mean by about two
fifths of the window's half-width, so a steady behaviour's next window straddles it most of the time and reads
``undecided`` (about 80% at the default window), while it reads ``missed`` under 5% of the time.
``undecided-bar`` is for a host that wants to hear "not shown cleared", never a failure.

**A bar meant to gate a schedule is seeded from its window** (:func:`schedule_window_proposals`), on the same reading:
a bar seeded from a ten-case campaign's case-clustered interval sits so low that the window catches a 15-point drop
only 7% to 40% of the time, by how alike the cases are.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import Field

from threetears.evals.analysis import reads as read_tier
from threetears.evals.analysis.bar_proposals import BaselineBarProposals, propose_bars_on_window
from threetears.evals.analysis.bundle.observations import split_coordinates
from threetears.evals.analysis.frozen_cases import frozen_case_reading
from threetears.evals.analysis.judge_profiles import judges_tiers
from threetears.evals.analysis.reads import hold_to_read_budget
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.stats import interval_clears
from threetears.evals.analysis.style import unread_trials_said
from threetears.evals.kernel.analysis_measures import BarAdjudication, BarDecision, BarVerdict
from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError
from threetears.evals.kernel.host import Bar, BarRegistry, EvalHost
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.models import EvalRun
from threetears.evals.schema.reading_states import Coordinate, StateOf
from threetears.evals.schema.schedule import (
    SCHEDULE_BAR_GATES,
    EvalSchedule,
    EvalScheduleFire,
    ScheduleDeclaration,
    schedule_doc_id,
)

#: How many of a schedule's latest slots are read first to find its window; all of them only when these hold too few.
_RECENT_SLOTS: Final = 200

#: The read a window's results are refused as past the read budget.
_WINDOW_READ = "schedule_bars_window"

#: How that read narrows.
_NARROW_THE_WINDOW = "state a smaller bars.window on the schedule, or fewer cases or repeats on its launch"

#: The gate token (``ScheduleBars.fail_on``) that hands on each decision it fails a run by: a campaign gate's own
#: mapping (:mod:`threetears.evals.analysis.gate`), so ``undecided-bar`` covers every bar not shown cleared or missed.
_GATED_BY: Final[dict[str, str]] = {
    "missed": "missed",
    "undecided": "undecided-bar",
    "no_interval": "undecided-bar",
    "no_data": "undecided-bar",
}

#: A judged bar whose judges are not calibrated: its instrument was not checked against people.
_JUDGES_UNCHECKED: Final = StateOf(state="set_aside", reason="instrument_unchecked")

#: A bar no observation in the window carries.
_NOT_RECORDED: Final = StateOf(state="not_available", reason="not_recorded")

#: A bar with an observation, but too few for an interval.
_TOO_FEW: Final = StateOf(state="not_available", reason="too_few")


class ScheduleBarVerdict(EvalBaseModel):
    """One registered bar read on one arm of a schedule's window: the bar, the reading, and what it came to.

    ``value``, the interval and ``n`` are over the arm's non-faulted results in the window, each read as its own case;
    ``n`` is those results. A window short of its size still states its reading, and reads ``undecided``.

    **Two fields say what it came to**, in the package's shared words: ``decision``, the bar's verdict in a campaign's
    own vocabulary (:data:`~threetears.evals.kernel.BarDecision`), and ``state``, the reading's shared state where it is
    not simply counted (:class:`~threetears.evals.schema.reading_states.StateOf`; None reads ``counted``). A judged bar
    whose judges are not calibrated is set aside, and an arm whose window is split is withheld on its coordinate: both
    carry no decision. A bar no observation carries is not available (``no_data``), as is one with too few for an
    interval (``no_interval``).
    """

    behavior: str = Field(description="The behaviour the bar is registered for, as the schedule's bars name it.")
    measure: str = Field(description="What the bar is read on: a host measure, or a judged dimension.")
    threshold: float = Field(description="The value the measure must reach.")
    direction: Literal["higher_is_better", "lower_is_better"] = Field(description="Which way clearing runs.")
    margin: float | None = Field(
        description="The measure's declared margin, the shortfall too small to act on; None holds it at the threshold."
    )
    variant_key: str = Field(description="The arm read.")
    value: float | None = Field(description="The arm's mean over the window; None where nothing carried it.")
    ci_low: float | None = Field(description="The interval's low end; None where no interval was estimable.")
    ci_high: float | None = Field(description="The interval's high end; None where no interval was estimable.")
    n: int = Field(ge=0, description="Results behind the value, each its own case.")
    decision: BarDecision | None = Field(
        description="`cleared` (the interval wholly on the good side of the threshold less the margin), `missed` "
        "(wholly on the bad side), `undecided` (it straddles the line, or the window is short of its size), "
        "`no_interval` (too few observations for one) or `no_data` (none carries the bar); None where the reading is "
        "set aside or withheld (`state`)."
    )
    state: StateOf | None = Field(
        description="The reading's shared state where it is not simply counted: set aside where its judges are not "
        "calibrated, withheld where the arm's window is split (on the coordinate named), not available where nothing "
        "or too little carries it. None reads counted."
    )
    reason: str = Field(description="Why, in words an operator acts on.")
    window_run_ids: list[str] = Field(description="The arm's runs in the window, oldest first.")
    window_runs: int = Field(ge=0, description="The window's completed runs (slots) since the schedule's boundary.")
    window_size: int = Field(ge=2, description="The completed runs the window pools when full.")


@dataclass(frozen=True)
class ScheduleBarReading:
    """What one completed slot's bars read: every verdict, and the window they were read over.

    :ivar verdicts: Every registered bar on every arm, in bar order, then arm order.
    :ivar window: The window's completed slots, oldest first.
    :ivar size: The completed runs the window pools when full.
    :ivar start: The slot the window's series starts at (its boundary, or the schedule's first completed slot), or
        the window's oldest slot when it is full.
    :ivar unread: Why no bar was read at all, where the behaviour has no bar a schedule reads; None otherwise.
    """

    verdicts: tuple[ScheduleBarVerdict, ...]
    window: tuple[EvalScheduleFire, ...]
    size: int
    start: str
    unread: str | None = None

    def delivered(self, fail_on: Sequence[str]) -> list[ScheduleBarVerdict]:
        """The verdicts a sink is handed: each whose decision a token of ``fail_on`` names, as a campaign's gate maps
        them, and every one whose reading is not counted (set aside, withheld, or not available): a check asked for
        and not made is said on every run, never left silent because ``fail_on`` names no token for it.

        :param fail_on: The schedule's ``ScheduleBars.fail_on``.
        :return: The verdicts, in reading order; empty where every bar cleared, or failed by no token stated.
        """
        return [
            verdict
            for verdict in self.verdicts
            if verdict.state is not None or _GATED_BY.get(verdict.decision or "") in fail_on
        ]


def _window(
    fires: Sequence[EvalScheduleFire], through: EvalScheduleFire, size: int
) -> tuple[list[EvalScheduleFire], str, bool]:
    """The window ending at ``through``: its completed slots, oldest first, the slot its series starts at, and whether
    that start was found among ``fires``.

    Walked newest first from ``through``: each completed slot due before it joins until ``size`` have, and a slot
    with a boundary joins and ends the walk, since it starts the series. Walking off the end of ``fires`` found the
    series' start only where ``fires`` holds every slot of the schedule.
    """
    series = [
        through,
        *sorted(
            (
                fire
                for fire in fires
                if fire.outcome == "completed" and fire.id != through.id and fire.due_at < through.due_at
            ),
            key=lambda fire: fire.due_at,
            reverse=True,
        ),
    ]
    window: list[EvalScheduleFire] = []
    for fire in series:
        window.append(fire)
        if fire.boundary:
            return window[::-1], fire.slot, True
        if len(window) == size:
            return window[::-1], fire.slot, True
    return window[::-1], window[-1].slot, False


def _schedule_window(
    host: EvalHost, schedule: EvalSchedule, through: EvalScheduleFire
) -> tuple[list[EvalScheduleFire], str]:
    """The window of ``schedule`` ending at its completed slot ``through``, oldest first, and the slot its series
    starts at.

    :param host: The host whose store is read.
    :param schedule: The schedule.
    :param through: Its completed slot the window ends at, included whether or not it is stored yet.
    :return: The window's completed slots, and its start.
    """
    size = schedule.declaration.bars.window_for(schedule.declaration.launch.k_runs)
    query = host.storage.query_schedule_fires
    fires = query(through.scope_id, schedule_id=schedule.id, latest=_RECENT_SLOTS)
    window, start, found = _window(fires, through, size)
    if not found and len(fires) >= _RECENT_SLOTS:
        window, start, _ = _window(query(through.scope_id, schedule_id=schedule.id), through, size)
    return window, start


def _window_results(
    host: EvalHost, scope_id: str, window: Sequence[EvalScheduleFire]
) -> tuple[list[EvalRun], list[ResultView], dict[str, list[Coordinate]]]:
    """The window's completed runs, in slot then arm order, their results, held to the read tier's budget, and each
    arm the cells would keep apart, with the coordinates it is split on.

    A window lies within one boundary, so no pinned input moved inside it; but the model that answered and a host
    measure's definition are no pinned inputs, and an arm whose window holds two of either is two cells a campaign
    would never pool. It is asked here, as a campaign's cells ask it (:func:`split_coordinates`).

    :raises ValidationFailedError: The window's runs are past the read budget.
    """
    run_ids = [run_id for fire in window for run_id in fire.run_ids]
    by_id = {run.id: run for run in host.storage.load_eval_runs(run_ids, scope_id)}
    runs = [by_id[run_id] for run_id in run_ids if run_id in by_id and by_id[run_id].status == "completed"]
    budget = read_tier.READING_BUDGET
    hold_to_read_budget(_WINDOW_READ, scope_id, runs, budget=budget, how=_NARROW_THE_WINDOW)
    results: list[ResultView] = list(host.storage.iter_result_readings([run.id for run in runs], scope_id))
    hold_to_read_budget(_WINDOW_READ, scope_id, runs, budget=budget, how=_NARROW_THE_WINDOW, returned=len(results))
    by_arm: dict[str, list[ResultView]] = {}
    for result in results:
        by_arm.setdefault(result.variant_key, []).append(result)
    split = {arm: coordinates for arm, members in by_arm.items() if (coordinates := split_coordinates(runs, members))}
    return runs, results, split


def _split_words(coordinates: Sequence[Coordinate]) -> str:
    """The coordinates an arm is split on, as a reason names them."""
    return " and ".join(coordinate.replace("_", " ") for coordinate in coordinates)


def read_schedule_bars(host: EvalHost, schedule: EvalSchedule, through: EvalScheduleFire) -> ScheduleBarReading:
    """Read every bar registered for the schedule's behaviour on its window ending at the completed slot ``through``.

    Synchronous and side-effect free: it reads the store and delivers nothing, so a host can ask it of a slot already
    settled.

    :param host: The host whose store, measures and bars are read.
    :param schedule: The schedule; its ``bars.behavior`` names the bars.
    :param through: The completed slot the window ends at.
    :return: Every verdict, on every arm the window holds, and the window.
    :raises ValueError: The schedule names no behaviour for its bars.
    :raises ValidationFailedError: The window's results are past the read tier's budget.
    """
    stated = schedule.declaration.bars
    if stated.behavior is None:
        raise ValueError(f"schedule {schedule.declaration.name!r} names no behaviour for its bars")
    behavior = stated.behavior
    size = stated.window_for(schedule.declaration.launch.k_runs)
    readable = _registered_bars(behavior, host.profile.bars)
    if not readable:
        return ScheduleBarReading(
            verdicts=(),
            window=(),
            size=size,
            start=through.slot,
            unread=f"the host registers no bar for behaviour {behavior!r}, so no bar was read on "
            "this run; register one (bars_propose seeds it from the schedule's window), or empty bars.fail_on",
        )
    window, start = _schedule_window(host, schedule, through)
    runs, results, split = _window_results(host, through.scope_id, window)
    reading = frozen_case_reading(runs, results, profile=host.profile)
    # Tiered as a campaign over the window's runs tiers its judges: their agreement with people's ratings and with
    # themselves on these results, and, where that decides nothing, their stored profiles. Read on the window's own
    # results, which are held to the read budget above.
    tiers = judges_tiers(host.storage, through.scope_id, runs, results) if any(bar.judged for bar in readable) else []
    adjudications = reading.adjudications(behavior, tiers=tiers, profile=host.profile)
    run_ids_by_arm = {
        key[0]: [run.id for run in runs if any(result.eval_run_id == run.id for result in members)]
        for key, members in reading.results_by_cell.items()
    }
    shortfall = (
        f"{len(window)} of {size} runs since {start}: the window is short of its size, so no bar is decided on it yet"
        if len(window) < size
        else None
    )
    verdicts = [
        _verdict(
            behavior,
            adjudication,
            variant_key,
            verdict,
            shortfall=shortfall,
            split=split.get(variant_key, []),
            window_run_ids=run_ids_by_arm.get(variant_key, []),
            window_runs=len(window),
            window_size=size,
        )
        for adjudication in adjudications
        for variant_key, verdict in _verdicts_of(adjudication, list(run_ids_by_arm))
    ]
    return ScheduleBarReading(verdicts=tuple(verdicts), window=tuple(window), size=size, start=start)


def _registered_bars(behavior: str, registry: BarRegistry) -> list[Bar]:
    """The bars registered for ``behavior``, in registration order.

    None is on pass^k, which only a frontier reads: the engine declares that measure, a host may declare no measure of
    its name, and a host's bar must name a measure it declares or a judged dimension, so no registered bar can be on
    it. A campaign's own declared bar can, and a schedule reads none of those.
    """
    return [bar for bar in registry.bars if bar.behavior == behavior]


def _verdicts_of(adjudication: BarAdjudication, arms: Sequence[str]) -> list[tuple[str, BarVerdict | None]]:
    """Each arm and the adjudication's verdict on it; None on each arm where it gave none, as on a bar no result can
    carry."""
    if adjudication.state == "adjudicated":
        return [(verdict.variant_key, verdict) for verdict in adjudication.verdicts]
    return [(arm, None) for arm in arms]


def _verdict(
    behavior: str,
    adjudication: BarAdjudication,
    variant_key: str,
    verdict: BarVerdict | None,
    *,
    shortfall: str | None,
    split: Sequence[Coordinate],
    window_run_ids: list[str],
    window_runs: int,
    window_size: int,
) -> ScheduleBarVerdict:
    """One adjudicated verdict, read as a scheduled bar's: withheld where its judges are not calibrated or the bar
    cannot be read, undecided while the window is short, else the bar's three-valued rule."""
    higher = adjudication.direction == "higher_is_better"
    tier = None if verdict is None else verdict.judge_evidence_tier
    margin = None if verdict is None else verdict.margin
    n = 0 if verdict is None else verdict.n
    interval = (
        None
        if verdict is None or verdict.ci_low is None or verdict.ci_high is None
        else (verdict.ci_low, verdict.ci_high)
    )
    decision: BarDecision | None
    state: StateOf | None = None
    if split:
        decision, state = None, StateOf(state="withheld", reason="split", coordinate=split[0])
        reason = (
            f"its arm's window is split on {_split_words(split)}: its runs were answered by more than one model, or "
            "read under more than one definition of a host measure, which no boundary marks, so its results are cells "
            "a campaign keeps apart and no one figure is read for it until the window holds one"
        )
    elif verdict is None or verdict.value is None:
        decision, state = "no_data", _NOT_RECORDED
        reason = (
            f"no verdict can be read on it: {adjudication.reason or adjudication.state}"
            if verdict is None
            else "no result of its arm's window carries it"
        )
    elif tier is not None and tier != "calibrated":
        decision, state = None, _JUDGES_UNCHECKED
        reason = (
            f"its judges stand on {tier}, not calibrated, so no verdict on it is delivered; a person's ratings of its "
            "scores calibrate them (judge_profiles_list shows each judge's tier)"
        )
    elif shortfall is not None:
        decision, reason = "undecided", shortfall
    elif interval is None:
        decision, state = "no_interval", _TOO_FEW
        reason = (
            f"it was observed {n} time(s) in the window, and no interval is estimable from fewer than two"
            if n < 2
            else "no interval is estimable on its values in the window"
        )
    else:
        slack = margin or 0.0
        line = adjudication.threshold - slack if higher else adjudication.threshold + slack
        # A sink's reason is printed on no page: the off-page forms spell its figures, by the lone figure rule.
        forms = PageForms.off_page()
        span = f"[{forms.lone(interval[0]).text}, {forms.lone(interval[1]).text}]"
        at = forms.lone(line).text
        cleared = interval_clears(interval, adjudication.threshold, margin=margin, higher_is_better=higher)
        failed = 0 if verdict is None else verdict.n_failed_left_out
        if cleared is True and failed:
            decision = "undecided"
            reason = f"its interval {span} lies wholly on the good side of {at} only over the trials that were read"
        elif cleared is True:
            decision, reason = "cleared", f"its interval {span} lies wholly on the good side of {at}"
        elif cleared is False:
            decision, reason = "missed", f"its interval {span} lies wholly on the bad side of {at}"
        else:
            decision, reason = "undecided", f"its interval {span} straddles {at}"
        if verdict is not None and (unread := unread_trials_said(verdict.n_unread, verdict.n_unread_left_out, failed)):
            reason += f" ({unread})"
    return ScheduleBarVerdict(
        behavior=behavior,
        measure=adjudication.measure_id,
        threshold=adjudication.threshold,
        direction=adjudication.direction,
        margin=margin,
        variant_key=variant_key,
        value=None if verdict is None else verdict.value,
        ci_low=None if interval is None else interval[0],
        ci_high=None if interval is None else interval[1],
        n=n,
        decision=decision,
        state=state,
        reason=reason,
        window_run_ids=window_run_ids,
        window_runs=window_runs,
        window_size=window_size,
    )


def refuse_unreadable_bars(declaration: ScheduleDeclaration, registry: BarRegistry) -> None:
    """Refuse bars a tick could never read, where a schedule is written: a gate token this build does not know, a
    window under 2, a blank behaviour, verdicts asked for with no behaviour named, or a behaviour ``registry`` registers
    no bar for.

    Never where a stored schedule is read: one unreadable schedule leaves its whole scope unticked, and a tick reads
    only the tokens it knows.

    :param declaration: The schedule as written.
    :param registry: The host's registered bars.
    :raises ValidationFailedError: As above.
    """
    stated = declaration.bars
    name = declaration.name
    if unknown := sorted({token for token in stated.fail_on if token not in SCHEDULE_BAR_GATES}):
        raise ValidationFailedError(
            f"schedule {name!r} fails its runs on {unknown}, which no bar verdict is",
            remedy=f"name only {', '.join(SCHEDULE_BAR_GATES)} in bars.fail_on, or none to read no bar",
            details={"fail_on": unknown},
        )
    if stated.window is not None and stated.window < 2:
        raise ValidationFailedError(
            f"schedule {name!r} pools {stated.window} run in its bars' window, and a window pools at least 2",
            remedy="state bars.window as 2 or more, or leave it out to pool ceil(14 / launch.k_runs)",
        )
    if stated.behavior is not None and not stated.behavior.strip():
        raise ValidationFailedError(
            f"schedule {name!r} names a blank behaviour for its bars, which no bar is registered for",
            remedy="state bars.behavior: the behaviour whose registered bars the schedule's runs are held to, or leave "
            "it out where bars.fail_on is empty",
        )
    if not stated.fail_on:
        return
    if stated.behavior is None:
        raise ValidationFailedError(
            f"schedule {name!r} fails its runs on {stated.fail_on} but names no behaviour whose bars they are held to",
            remedy="state bars.behavior: the behaviour whose registered bars the schedule's runs are held to",
        )
    if not _registered_bars(stated.behavior, registry):
        raise ValidationFailedError(
            f"schedule {name!r} fails its runs on {stated.fail_on}, but the host registers no bar for behaviour "
            f"{stated.behavior!r}, so no verdict could ever be read",
            remedy="name a behaviour the host registers bars for, or register one (bars_propose seeds it from the "
            "schedule's window), or leave bars.fail_on empty",
            details={"behavior": stated.behavior},
        )


def schedule_window_proposals(host: EvalHost, name: str, scope_id: str) -> BaselineBarProposals:
    """Propose bars from a schedule's latest window, on the reading its bars are read by.

    The window ends at the schedule's latest completed slot (:func:`_schedule_window`), and every result in it is read as
    its own case (:func:`~threetears.evals.analysis.bar_proposals.propose_bars_on_window`). The proposals are
    registered under the behaviour the schedule's bars name. Nothing is registered.

    :param host: The host whose store, measures and bars are read.
    :param name: The schedule's name.
    :param scope_id: The scope it lives in.
    :return: The proposals, and every reading none could be proposed on, with why; the window's runs and size.
    :raises NotFoundError: No schedule of that name.
    :raises ValidationFailedError: The schedule names no behaviour for its bars, has no completed slot, its latest
        window is short of its size, its window holds more than one arm, or its results are past the read tier's
        budget.
    """
    schedule, _ = host.storage.load_schedule_with_etag(schedule_doc_id(name), scope_id)
    if schedule is None:
        raise NotFoundError("schedule", name, remedy="name a schedule the scope holds, as its host declared it")
    behavior = schedule.declaration.bars.behavior
    if behavior is None or not behavior.strip():
        raise ValidationFailedError(
            f"schedule {name!r} names no behaviour for its bars, so there is none to register proposals under",
            remedy="state bars.behavior in the schedule's declaration, through the host's own edit of it: the "
            "behaviour its runs are held to",
        )
    latest = next(
        (
            fire
            for fire in host.storage.query_schedule_fires(scope_id, schedule_id=schedule.id, latest=_RECENT_SLOTS)
            if fire.outcome == "completed"
        ),
        None,
    )
    if latest is None:
        raise ValidationFailedError(
            f"schedule {name!r} has no completed run among its latest {_RECENT_SLOTS} slots, so it has no window to "
            "measure",
            remedy="propose once the schedule has completed runs, or from a baseline campaign",
        )
    size = schedule.declaration.bars.window_for(schedule.declaration.launch.k_runs)
    window, start = _schedule_window(host, schedule, latest)
    if len(window) < size:
        raise ValidationFailedError(
            f"schedule {name!r}'s latest window holds {len(window)} of {size} completed runs since {start}, and a bar "
            "seeded on fewer runs than it is read on sits too low to catch the drop it is sized for",
            remedy="propose once the window is full, or state a smaller bars.window on the schedule",
            details={"schedule": name, "window_runs": len(window), "window_size": size},
        )
    runs, results, split = _window_results(host, scope_id, window)
    if split:
        raise ValidationFailedError(
            f"schedule {name!r}'s latest window is split on "
            + "; ".join(f"{_split_words(coordinates)} (arm {arm})" for arm, coordinates in split.items())
            + ": its results are cells a campaign keeps apart, and a bar is seeded on one",
            remedy="propose once the window holds one answering model and one definition of each host measure",
            details={"schedule": name, "split": {arm: list(coordinates) for arm, coordinates in split.items()}},
        )
    return propose_bars_on_window(
        host,
        behavior=behavior,
        schedule=name,
        reading=frozen_case_reading(runs, results, profile=host.profile),
        window_run_ids=[run.id for run in runs],
        window_size=size,
        frozen_cases=len({result.test_case_id for result in results}),
    )


__all__ = [
    "ScheduleBarReading",
    "ScheduleBarVerdict",
    "read_schedule_bars",
    "refuse_unreadable_bars",
    "schedule_window_proposals",
]
