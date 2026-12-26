"""The floors on an aspect, each read on one candidate: broken, held or unclear, and why.

A floor (:class:`~threetears.evals.kernel.declaration.Floor`) is a typed clause on one aspect:
``RateDrop(max_points=10)`` (no pass rate may drop by more than 10 points against the control) or ``CostLower()``
(the candidate must cost less per reply). **A floor warns.** It never decides the page or removes an option: code
reports, the writer recommends and a person decides, so a broken floor has a line on the page's first screen and the call that
adopts the candidate anyway records it as overridden. Read broken on an asked aspect, it caps the candidate's standing
in code's dominance read (:mod:`~threetears.evals.analysis.report.call`).
:func:`evaluate_floor` reads one floor on one candidate (:func:`read_floor` with the per-rate detail the page prints),
and :func:`aspect_pass_rate` reads the aspect's overall pass rate on a candidate, which the campaign's readings compare.

**Each floor is read at its nominal level, with no correction.** A floor is read intersection-union: it is broken where
any rate it reads is shown past it, so each rate is read on its own two-sided bounded interval at
:data:`~threetears.evals.analysis.stats.INTERVAL_LEVEL` (each end a 2.5% one-sided claim), computed again from per-case
values, never at the family's Bonferroni level: a warning that fires less often for every floor added is no warning.
**Except under a plan of looks** (``AspectDesign.planned_looks`` = L, read off the bundle's ``reading_scope.looks``):
``held`` claims the candidate is no worse, and the claim is made at every look, so it is read at
``1 − (1 − level)/L`` (:func:`~threetears.evals.analysis.significance.looks_confidence`) and holds its tail over all L
where each look's size was fixed before its data (over planner-sized extends this is not shown: the cost floor's held
row measures 2.38% and 2.44% against its 2.5% tail with upper bounds above it, and no rate floor's held row is measured);
broken and unclear still warn at the nominal level at every look. The overall pass rate's and the cost per reply's values are the bundle's ``floor_contrasts``, carried whatever the
family compares; a check's are its family comparison's (``case_values``). Each rate a rate floor reads (the overall pass
rate and each check's, or the one reading it names) is in one of three states, and so is cost, on its own interval:

- **Broken.** Every arm has at least the case floor of usable cases
  (:data:`~threetears.evals.analysis.report.verdict.MIN_CASES`), and the bounded interval on the candidate minus the
  control lies wholly past the margin: the drop nearest zero it allows is still more than the margin, as is the drop
  with every lost trial given its best outcome. Only this reads as a regression.
- **Held.** Every arm is at the case floor, and the bounded interval bounds the drop at or below the margin, as does the
  bound over lost trials. A non-inferiority claim never reads a t interval, the one a contrast on a reading that is no
  rate prints: on a rate's coarse per-case shares it holds too often (``docs/measuring-soundly.md``).
- **Unclear**, with the reason in plain words. That includes a drop past the margin on the point estimate alone, whose
  interval reaches back within it: its reason says the point estimate is past and gives the interval, so it never reads
  as a measured regression. A rate both arms pass on every trial, or on none, and that no interval reads either way,
  cannot separate them, and its reason says so with the counts, before any other reason.
- **A rate floor** is broken when one rate it reads is broken, held when every one is held, and otherwise unclear.
- **Cost.** Read as a rate is, on the t interval on the per-case cost difference at the nominal level (cost declares no
  range, so no bounded interval exists): broken where every arm is at the case floor and the interval lies wholly above
  zero, held where it lies wholly below, unclear otherwise. Cost compared on no case, or alike on every case, is
  unclear and says which.

**Each reason says the counts and the margin in words, naming the arms, and only the rate it is about.** A broken rate
reads ``v2 passed 14 of 60 to v1's 29, a drop that exceeds the margin of 10 points on its whole interval (at least
12.3)``; one past the margin on its point estimate alone ``v2's drop is past 10 points on the point estimate alone, not
on its interval (from a gain of 35.5 to a drop of 92.7)``; one whose interval reaches past the margin ``v2's drop is not
shown to stay within 10 points (it could be as much as 53.6)``; one both arms pass on no trial ``the pass rate cannot
separate the arms (both 0 of 18)``. A rate past the floor's first is named in its reason.

Every sentence here names the arms by the names the page gives them, never by their role in the comparison.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import reduce
from statistics import NormalDist
from typing import Annotated, Literal, NamedTuple, cast

from pydantic import Field

from threetears.evals.analysis.bundle.trials import holds_a_check
from threetears.evals.analysis.cells import MEASURE_DEFINITIONS_DIMENSION, unread_arms
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    TRIAL_PASS_NAME,
    AnalysisContextBundle,
    ArmScoreboard,
    ComparisonFamily,
    FamilyComparison,
    FloorContrast,
    UnknownPasses,
)
from threetears.evals.analysis.depth import case_spread
from threetears.evals.analysis.separation import POWER, EveryCaseAlike, PastAnyPlan, reading_cases_to_settle
from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    PROJECTION_CASE_CAP,
    UNPAIRED_PROJECTION_CAP,
    UNPAIRED_PROJECTION_RESOLUTION,
    SMALL_N_BAND_FLOOR,
    bounded_cases_to_clear,
    bounded_difference_interval,
    covering_interval,
    cases_to_clear,
    difference_interval,
    interval_holds,
    interval_permits_separation,
    t_critical_two_sided,
)
from threetears.evals.analysis.said import Said, SaidFigure
from threetears.evals.analysis.significance import look_parts, looks_confidence
from threetears.evals.analysis.style import (
    code,
    declared_check_name,
    humanize,
    judged_name,
    measure_name,
    LATE_COMPARISON,
    unfinished_said,
    unknown_passes_said,
)
from threetears.evals.kernel.analysis_measures import MeasureSummary
from threetears.evals.kernel.declaration import CostLower, DecisionClause, Floor, RateDrop
from threetears.evals.kernel.metrics import ACCURACY_MEASURE, MATCH_MEASURE, goal_check_of, reads_as_rate, rule_rates
from threetears.evals.schema.base import EvalDocumentModel

#: Where one floor stands on one candidate, and where each rate it reads does: the values of :data:`FloorState`.
FloorOutcome = Literal["broken", "held", "unclear"]

#: Where one floor stands for one candidate. ``broken``: the evidence shows the candidate past the floor. ``held``: it
#: shows the candidate within it. ``unclear``: neither, the reason saying why.
FloorState = Literal["broken", "held", "unclear"]


#: Which reason one floor's status rests on, or one rate's it reads (:attr:`FloorDecision.case`), each the sentence
#: :func:`_floor_reason` words: a rate ``broken`` (shown past the margin on its whole interval) or ``held`` (shown within
#: it); unclear because it is ``inseparable`` (both arms passed every trial or none), ``too_few_past`` or
#: ``too_few_unshown`` (under the case floor, its point estimate past the margin or not), ``past_uncomputed``,
#: ``past_lost_trials`` or ``past_point_only`` (past on the point estimate alone: no interval computed, the lost trials
#: could still bring it within, or its interval reaches back within), ``unshown_uncomputed``, ``unshown_reaches`` or
#: ``unshown_lost_trials`` (not shown within: no interval computed, its interval reaching past, or the lost trials could
#: still take it past); ``unfinished``, a rate or a cost shown within its floor while a run it reads has trials to come;
#: ``late``, one shown within it on a comparison that came after the campaign's first could be read, under a plan of looks;
#: a floor that read no rate because none was ``unmeasured`` on both arms, or its usable cases were
#: ``uncounted``; and a cost floor's: ``cost_unmeasured``, ``cost_uncompared`` (no case carries it on both arms),
#: ``cost_too_few``, ``cost_alike`` (every case cost alike, so no interval exists), ``cost_more`` (broken),
#: ``cost_less`` (held) and ``cost_unseparated``.
_FloorCase = Literal[
    "broken",
    "held",
    "inseparable",
    "too_few_past",
    "too_few_unshown",
    "past_uncomputed",
    "past_lost_trials",
    "past_point_only",
    "unshown_uncomputed",
    "unshown_reaches",
    "unshown_lost_trials",
    "unfinished",
    "late",
    "unmeasured",
    "uncounted",
    "cost_unmeasured",
    "cost_uncompared",
    "cost_too_few",
    "cost_alike",
    "cost_more",
    "cost_less",
    "cost_unseparated",
]


#: The cases a floor shown within its margin stands as where nothing may be claimed of the comparison, whatever its cases.
_CLAIMS_NOTHING: frozenset[_FloorCase] = frozenset({"unfinished", "late"})


class FloorDecision(EvalDocumentModel):
    """Why one floor stands as it does on one candidate, or one rate it reads does, as structured facts: which reason
    applies, the rate it is about by key, and the numbers it rests on. No name: a page words it when it is rendered
    (:func:`_floor_reason`, :meth:`FloorStatus.reason`), naming the rate as the page names it, so renaming a measure
    moves no campaign fingerprint (owner ruling, 2026-11-11: names are presentation, never evidence)."""

    case: Literal[
        "broken",
        "held",
        "inseparable",
        "too_few_past",
        "too_few_unshown",
        "past_uncomputed",
        "past_lost_trials",
        "past_point_only",
        "unshown_uncomputed",
        "unshown_reaches",
        "unshown_lost_trials",
        "unfinished",
        "late",
        "unmeasured",
        "uncounted",
        "cost_unmeasured",
        "cost_uncompared",
        "cost_too_few",
        "cost_alike",
        "cost_more",
        "cost_less",
        "cost_unseparated",
    ] = Field(
        description=(
            "Which reason applies, each one sentence a page words: a rate `broken` or `held`; unclear as "
            "`inseparable`, `too_few_*`, `past_*` or `unshown_*`; `unfinished`, where it would read held and a run it "
            "reads has trials to come, `late` where it came after the campaign's first comparison could be read; a floor that read no rate as `unmeasured` or `uncounted`; and a cost floor's "
            "`cost_*`."
        )
    )
    # Left out of the document but on an unfinished one.
    waits_on: tuple[bool, bool] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="For `unfinished`: whether a run of the control's has trials to come, then one of the candidate's.",
    )
    measure: str | None = Field(
        default=None,
        description=(
            "The key of the measure whose rate the reason is about, a judged dimension's id where `judged`; None for "
            "the trials' own pass rate, a cost floor, and a floor that read no rate."
        ),
    )
    judged: bool = Field(default=False, description="Whether `measure` is a judged dimension's id.")
    named: bool = Field(
        default=False, description="Whether the reason names its rate, as every rate past a floor's first is."
    )
    reading: str | None = Field(
        default=None,
        description=(
            "For `unmeasured`: the reading the floor's clause names (a check's verbatim text, a measure's or judged "
            "dimension's key); None for a floor on every pass rate."
        ),
    )
    margin: float | None = Field(default=None, description="The floor's margin, in points; None for a cost floor.")
    # Left out of the document while unset, so a decision no unknown trial keeps open reads as it did.
    unknown_passes: tuple[tuple[int, int], tuple[int, int]] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="On an unclear rate that the trials with a known pass alone would decide: the control's trials whose "
        "pass is unknown and those it ran, then the candidate's.",
    )
    control_passed: int | None = Field(default=None, description="What the control passed, where the reason counts.")
    control_n: int | None = Field(default=None, description="What the control measured, likewise.")
    candidate_passed: int | None = Field(default=None, description="What the candidate passed, likewise.")
    candidate_n: int | None = Field(default=None, description="What the candidate measured, likewise.")
    fewest: int | None = Field(
        default=None,
        description=(
            "The fewer usable cases of the two arms: for a reason under the case floor, and for a cost floor read "
            "held (`cost_less`), whose claim rests on that many cases (`cost_held_note`)."
        ),
    )
    low: float | None = Field(
        default=None,
        description=(
            "The drop in points the reason states as its low figure: `broken`'s least drop (`at least`), "
            "`past_point_only`'s near end of the interval."
        ),
    )
    high: float | None = Field(
        default=None,
        description=(
            "The drop in points the reason states as its high figure: the worst drop the interval allows, which "
            "`held` says (`at most`) where it is above zero, `unshown_reaches` (`as much as`) and `past_point_only` "
            "(its far end)."
        ),
    )


class FloorRate(EvalDocumentModel):
    """One rate a rerun must settle for a floor to be settled, and what a rerun of it is sized from."""

    reading: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The rate, as a floor's clause names it; left out for the trials' own pass rate, which none names.",
    )
    change: float = Field(
        description=(
            "The candidate minus the control on the rate, in points (positive = better): the mean of the per-case "
            "shares its interval reads."
        )
    )
    cases: int = Field(
        ge=0,
        description="The cases the change is read on, each arm: fewer than the aspect's where only some carry the rate.",
    )
    case_spread: float | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "One case's spread of the change, in points, where the two arms' cases pair (`Precision.case_spread` on "
            "the pass rate); left out where they do not, and each arm is read on cases of its own."
        ),
    )


class FloorStatus(EvalDocumentModel):
    """One floor for one candidate: broken, held or unclear, and why, as facts a page words (:meth:`reason`)."""

    floor: str = Field(description="The floor's key (`Floor.key`): what a recorded call names an override by.")
    aspect: str = Field(description="The label of the aspect the floor is read on.")
    arm: str = Field(description="The candidate's variant key.")
    arm_label: str = Field(description="What a reader calls the candidate.")
    status: FloorState = Field(description="`broken`, `held` or `unclear`.")
    reading: str | None = Field(
        description=(
            "The rate that decided the status, named as a clause names a reading (a check's verbatim text, a "
            "measure's or judged dimension's key): for a floor reading every pass rate, the one that broke it, or "
            "held or unclear the one nearest breaking; for a floor on one reading, that reading. None for a cost "
            "floor, and for the trials' own pass rate, which no clause names; the floor key says which kind it is."
        )
    )
    interval: tuple[float, float] | None = Field(
        description=(
            "The interval the status was read on, low then high, in the clause's units: points of pass rate for a "
            "rate floor, dollars per reply for a cost floor; the candidate minus the control. None when none was read."
        )
    )
    decision: FloorDecision = Field(
        description=(
            "Why, as facts: which reason applies, the rate it is about by key, and the numbers it rests on. A page "
            "words it (:meth:`reason`), naming the rate as it names it."
        )
    )
    margin: float | None = Field(
        default=None,
        description="A rate floor's margin, in points: the most the candidate's rate may drop. None for a cost floor.",
    )
    worst_drop: float | None = Field(
        default=None,
        description=(
            "The largest drop in points the deciding rate's interval allows: the worst case the floor is read against. "
            "None for a cost floor, or with no interval."
        ),
    )
    short_by: float | None = Field(
        default=None,
        description=(
            "For an unclear floor only: how far the worst case lies past the margin, in points (`worst_drop` less "
            "`margin`), which is how far the floor is from being shown held. None for a held floor, for a broken one "
            "(its breach is the interval and reason it carries, not this figure: `worst_drop` is the far end of the "
            "interval, not how far the floor is broken), where the worst case lies within the margin, and for a cost "
            "floor. A floor speaks for the one rate it read, never its whole aspect."
        ),
    )
    # Left out of the document when it holds none, so a status frozen before the field, one decided by the trials' own
    # pass rate alone and a cost floor's read as they did.
    to_settle: list[FloorRate] = Field(
        default_factory=list,
        exclude_if=lambda rates: not rates,
        description=(
            "The rates a rerun must settle for the floor to be settled, each with what it is sized from, the one that "
            "decided the status first: every rate an unclear floor leaves open, since it holds only when each does; "
            "else the deciding one alone (an unclear one past its margin among them), since any one breaks it. Left "
            "out where that is the trials' own pass rate alone, whose change and spread the aspect's reading states."
        ),
    )

    def reason(self, name: str, *, control: str) -> str:
        """Why, in one plain sentence naming the arms and the rate, with the counts it rests on: worded when a page is
        rendered, since the readings hold the rate by its key and no name is evidence (owner ruling, 2026-11-11).

        :param name: What the page calls what the reason is about (:func:`floor_subject`): the deciding rate, or the
            reading a floor found unmeasured; unread for a reason that names neither.
        :param control: What the page calls the control.
        :return: The sentence, its figures as a campaign's readings spell them (:meth:`Said.stored`).
        """
        return _floor_reason(self.decision, name=name, control=control, candidate=self.arm_label).stored()


#: The fewest usable cases on every arm before a rate floor can be read broken or held: the page's case floor.
_FLOOR = SMALL_N_BAND_FLOOR

#: The share range every rate a floor reads lies in, which its bounded interval is read on.
_RATE_RANGE = (0.0, 1.0)


@dataclass(frozen=True)
class RateReading:
    """One pass rate on both arms: passed of measured, how many trials each could still add, and its interval.

    ``interval`` is the bounded interval on the arm minus the control, as a share (0 to 1) with higher better, at
    ``confidence`` (the nominal :data:`~threetears.evals.analysis.stats.INTERVAL_LEVEL`), computed from ``samples``;
    None where the bundle carries no per-case values for the rate. ``measure`` is the measure's key, None for the
    trials' own pass rate. ``samples`` are the control's and the arm's per-case values, higher better, which a
    projection reads again at more cases (:func:`project_rate`); ``paired`` whether they are one-to-one; ``rig`` the
    test setup (apparatus class) they were read under, None with no per-case values. ``trials`` are each side's usable
    trials per case, aligned with ``samples``, and ``passes`` each side's trials passed per case: carried on the overall
    pass rate, None elsewhere. Each case's share
    weighs the same in the interval whatever its trials, while the passed-of-measured counts pool every trial.
    ``judged`` says ``measure`` is a judged dimension's id, which the rate is named by as one (:func:`_rate_name`).
    ``unknown`` is the trials whose pass is unknown, where there are any: every interval read here covers the rate with
    each of them failed and with each passed.
    ``looks`` is the looks a claim that the drop stays within a margin shares its error with, where that is more than one:
    for a floor those the aspect's design plans, and for the margin the aspect accepts those this look allows for
    (:func:`~threetears.evals.analysis.significance.look_parts`, planned or not). The claim is then
    read on the interval at :func:`~threetears.evals.analysis.significance.looks_confidence`
    (:meth:`held_worst_drop`), so it holds its tail over every look counted whose size was fixed before its data (over
    planner-sized extends, not shown); a drop shown past the margin is read at
    ``confidence`` whatever is planned, so it warns at every look.
    ``waits_on`` is whether a run of the control's has trials to come, and one of the arm's: no claim that the drop stays
    within a margin is made until none has, and a drop shown past it still warns. Nor is one made where the comparison
    came ``late``, after the campaign's first could be read under a plan of looks
    (:mod:`~threetears.evals.analysis.bundle.counted`): its looks are in no count.
    """

    name: str
    control_passed: int
    control_n: int
    candidate_passed: int
    candidate_n: int
    control_remaining: int = 0
    candidate_remaining: int = 0
    interval: tuple[float, float] | None = None
    measure: str | None = None
    samples: tuple[tuple[float, ...], tuple[float, ...]] | None = None
    paired: bool = True
    confidence: float | None = None
    rig: str | None = None
    trials: tuple[tuple[int, ...], tuple[int, ...]] | None = None
    passes: tuple[tuple[int, ...], tuple[int, ...]] | None = None
    judged: bool = False
    looks: int | None = None
    unknown: UnknownPasses | None = None
    waits_on: tuple[bool, bool] = (False, False)
    late: bool = False

    def interval_at(self, confidence: float) -> tuple[float, float] | None:
        """The bounded interval on ``samples`` at ``confidence``; where some trials' pass is ``unknown``, one that covers
        the difference with every one of them failed and with every one passed, so whatever is read off it holds both
        ways. None with no per-case values."""
        if self.samples is None:
            return None
        both_ways = [] if self.unknown is None else [self.unknown.at_worst, self.unknown.at_best]
        return covering_interval(
            [
                bounded_difference_interval(*sides, paired=paired, value_range=_RATE_RANGE, confidence=confidence)
                for sides, paired in (
                    (self.samples, self.paired),
                    *((each, self.unknown is not None and self.unknown.paired) for each in both_ways),
                )
            ]
        )

    def held_open(self, control: str, candidate: str) -> str | None:
        """Why no claim is made where the trials with a known pass alone would make one: those whose pass is unknown are
        enough to change it, by arm. None where they are not the reason.

        :param control: What the sentence calls the control.
        :param candidate: What it calls the arm.
        :return: The sentence, with no closing stop.
        """
        if self.unknown is None or self.interval is None or (alone := self.known().interval) is None:
            return None
        if not interval_permits_separation(alone) or interval_permits_separation(self.interval):
            return None
        return unknown_passes_said(
            control,
            candidate,
            unknown=(self.unknown.control, self.unknown.contrast),
            ran=(self.unknown.control_ran, self.unknown.contrast_ran),
            whole_pass=self.measure is None,
        )

    def known(self) -> RateReading:
        """The rate read on the trials whose pass is known alone, as if no other had run."""
        if self.unknown is None or self.confidence is None:
            return self
        alone = replace(
            self,
            unknown=None,
            control_remaining=max(0, self.control_remaining - self.unknown.control),
            candidate_remaining=max(0, self.candidate_remaining - self.unknown.contrast),
        )
        return replace(alone, interval=alone.interval_at(self.confidence))

    @property
    def control_ran(self) -> int:
        """Every trial the control ran."""
        return self.control_n + self.control_remaining

    @property
    def candidate_ran(self) -> int:
        """Every trial the arm ran."""
        return self.candidate_n + self.candidate_remaining

    @property
    def lost(self) -> tuple[int, int]:
        """The trials the setup lost, the control's and the arm's: those that could still be added, less the ones that ran and
        whose pass is unknown."""
        unread = (0, 0) if self.unknown is None else (self.unknown.control, self.unknown.contrast)
        return max(0, self.control_remaining - unread[0]), max(0, self.candidate_remaining - unread[1])

    def drop_bounds(self) -> tuple[float, float]:
        """The arm's drop from the control in points, at best and at worst for the arm."""

        def bounds(passed: int, n: int, remaining: int) -> tuple[float, float]:
            total = n + remaining
            return (passed / total, (passed + remaining) / total) if total else (0.0, 1.0)

        control_low, control_high = bounds(self.control_passed, self.control_n, self.control_remaining)
        candidate_low, candidate_high = bounds(self.candidate_passed, self.candidate_n, self.candidate_remaining)
        return 100 * (control_low - candidate_high), 100 * (control_high - candidate_low)

    def worst_drop(self) -> float | None:
        """The largest drop in points the interval allows; None without an interval."""
        return None if self.interval is None else -100 * self.interval[0]

    def held_worst_drop(self) -> float | None:
        """The largest drop in points the interval a claim of no worse than a margin reads allows: the interval's own
        (:meth:`worst_drop`), or where it shares its error with more than one look (``looks``) the bounded interval on the
        same per-case values at :func:`~threetears.evals.analysis.significance.looks_confidence`. None without an
        interval."""
        if not self.looks or self.looks <= 1 or self.samples is None or self.confidence is None:
            return self.worst_drop()
        interval = self.interval_at(looks_confidence(self.confidence, self.looks))
        return None if interval is None else -100 * interval[0]

    def least_drop(self) -> float | None:
        """The smallest drop in points the interval allows, negative where it allows a gain; None without an
        interval."""
        return None if self.interval is None else -100 * self.interval[1]

    def change(self) -> float:
        """The arm's rate minus the control's, in points: the mean of the per-case shares the interval reads, so it
        always lies in it; on the trial counts only where the rate carries no per-case shares."""
        if self.samples is None:
            return -self.point_drop()
        control, candidate = self.samples
        return 100 * (math.fsum(candidate) / len(candidate) - math.fsum(control) / len(control))

    def cases(self) -> int | None:
        """The cases the rate is read on, each arm: those both ran where they pair, else the fewer of the two arms'
        own. None where the rate carries no per-case shares."""
        return None if self.samples is None else min(len(side) for side in self.samples)

    def case_spread(self) -> float | None:
        """One case's spread of :meth:`change`, in points (:func:`~threetears.evals.analysis.depth.case_spread`): what a
        rerun of the rate is sized by. None where the arms' cases do not pair, or fewer than two do."""
        if self.samples is None or not self.paired:
            return None
        return case_spread(self.samples, self.trials, passes=self.passes)

    def point_drop(self) -> float:
        """The arm's drop from the control in points on what each measured: the point estimate, 0 where an arm
        measured nothing."""
        if not self.control_n or not self.candidate_n:
            return 0.0
        return 100 * (self.control_passed / self.control_n - self.candidate_passed / self.candidate_n)

    def degenerate(self) -> bool:
        """Whether both arms passed none of what they measured, or both passed all of it: a rate that cannot separate
        them."""
        if not self.control_n or not self.candidate_n:
            return False
        return (self.control_passed, self.candidate_passed) in ((0, 0), (self.control_n, self.candidate_n))

    def answers(self, reading: str) -> bool:
        """Whether this is the rate a floor naming ``reading`` reads: a check's by its verbatim text, any other
        measure's by its key."""
        return self.measure is not None and reading in (self.measure, goal_check_of(self.measure))

    def reading(self) -> str | None:
        """The rate as a floor's clause names it: a check by its verbatim text, any other measure by its key; None for
        the trials' own pass rate, which no clause names."""
        if self.measure is None:
            return None
        return goal_check_of(self.measure) or self.measure


@dataclass(frozen=True)
class FloorReadings:
    """What a floor is read against for one candidate.

    ``control_cases`` and ``candidate_cases`` are each arm's usable cases, None when not counted; ``cost_interval``
    is the t interval on the arm's cost per reply minus the control's at ``confidence``, computed from the per-case
    costs the bundle carries (``floor_contrasts``), uncorrected; None when none exists. ``cost_compared`` says whether
    any per-case costs were carried for the pair at all, so an absent interval reads as not compared or as no spread.
    ``check_names`` is each goal check's name by its expression (``AnalysisContextBundle.named_checks``), which a
    floor naming a check no rate here carries is said by. ``cost_held_interval`` is the cost interval a cost floor's
    ``held`` reads under a plan of more than one look, at ``cost_held_confidence``
    (:func:`~threetears.evals.analysis.significance.looks_confidence`); None reads ``cost_interval``. ``cost_cases`` is
    the cases those intervals read, the ones both arms priced where they pair; None reads the arms' own. ``waits_on`` is
    each rate's (:attr:`RateReading.waits_on`), read by a cost floor too, as ``late`` is.
    """

    rates: tuple[RateReading, ...]
    control_cost: float | None = None
    candidate_cost: float | None = None
    control_cases: int | None = None
    candidate_cases: int | None = None
    cost_interval: tuple[float, float] | None = None
    cost_compared: bool = False
    confidence: float = INTERVAL_LEVEL
    check_names: Mapping[str, str] = field(default_factory=dict)
    cost_held_interval: tuple[float, float] | None = None
    cost_held_confidence: float | None = None
    cost_cases: int | None = None
    waits_on: tuple[bool, bool] = (False, False)
    late: bool = False

    def fewest_cases(self) -> int | None:
        """The fewer usable cases of the two arms; None when either was not counted."""
        if self.control_cases is None or self.candidate_cases is None:
            return None
        return min(self.control_cases, self.candidate_cases)

    def run_cases(self) -> int | None:
        """The cases a run of today's size holds, each arm: those the overall pass rate is read on (the ones both arms
        ran, where they pair), else the fewer of the two arms' own; None where nothing counts them."""
        overall = self.pass_rate()
        read_on = None if overall is None else overall.cases()
        return self.fewest_cases() if read_on is None else read_on

    def read_by(self, clause: RateDrop) -> tuple[RateReading, ...]:
        """The rates ``clause`` reads: every one, or the one it names."""
        return self.rates if clause.reading is None else tuple(r for r in self.rates if r.answers(clause.reading))

    def pass_rate(self) -> RateReading | None:
        """The overall pass rate among :attr:`rates`: every usable trial's, the one rate carrying no measure; what
        :func:`aspect_pass_rate` reads alone. None where either arm is off the scoreboard."""
        return next((rate for rate in self.rates if rate.measure is None), None)


@dataclass(frozen=True)
class RateVerdict:
    """One rate a rate floor reads, read on its own: ``broken`` where it is shown past the floor, ``held`` where it is
    shown within it, ``unclear`` otherwise, with the reason in plain words about this rate alone, its figures held as
    numbers for the page to spell (:class:`~threetears.evals.analysis.said.Said`)."""

    rate: RateReading
    outcome: FloorOutcome
    decision: FloorDecision
    reason: Said


@dataclass(frozen=True)
class FloorVerdict:
    """One floor read on one candidate, with the reason in plain words and the floor as a sentence naming the arm, each
    with its figures held as numbers for the page to spell (:class:`~threetears.evals.analysis.said.Said`): a
    floor is read before any page's forms exist.

    ``rate`` is the rate that decided a rate floor: the first broken, else the unclear one nearest a regression, else
    the one whose drop the interval allows most; None for a cost floor. ``rates`` is each rate it read, with its own
    outcome. ``decision`` is the reason as facts, which ``reason`` words (:func:`_floor_reason`), as each rate's does.
    """

    floor: Floor
    outcome: FloorOutcome
    decision: FloorDecision
    reason: Said
    statement: Said
    rate: RateReading | None = None
    rates: tuple[RateVerdict, ...] = ()
    readings: FloorReadings | None = None

    def interval(self) -> tuple[float, float] | None:
        """The interval the outcome was read on, in the floor's units, the candidate minus the control: points of
        pass rate for a rate floor, dollars per reply for a cost floor. None when none was read."""
        if isinstance(self.floor.clause, CostLower):
            return self.readings.cost_interval if self.readings is not None else None
        if self.rate is None or self.rate.interval is None:
            return None
        low, high = self.rate.interval
        return 100 * low, 100 * high


def reading_words(reading: str, readings: FloorReadings | None, check_names: Mapping[str, str] | None = None) -> str:
    """A reading a floor names, as the page names it: the rate's own name where the arms carry it, else a check by its
    name (``check_names``, else the readings'), else a key in words, else a check's text as code (the campaign's
    readings, which pass no names)."""
    rates = readings.rates if readings is not None else ()
    if (rate := next((rate for rate in rates if rate.answers(reading)), None)) is not None:
        return rate.name
    names = check_names if check_names is not None else readings.check_names if readings is not None else {}
    if (named := names.get(reading)) is not None:
        return named
    return humanize("dimension", reading) if reading.isidentifier() else code(reading)


def floor_statement(
    clause: DecisionClause,
    *,
    candidate: str,
    readings: FloorReadings | None = None,
    check_names: Mapping[str, str] | None = None,
) -> Said:
    """One floor as the page says it, naming the arm, its margin held as declared for the page's forms to spell: ``no pass rate drops by more than 2 points``,
    ``no tone rate drops by more than 2 points``, ``v2 costs less per reply``.

    :param clause: The floor's clause.
    :param candidate: The arm it is read on, by name.
    :param readings: What the floor is read against, whose rate names a named reading is said by; None to say it
        from its key.
    :param check_names: Each goal check's name by its expression (``AnalysisContextBundle.named_checks``), for a
        floor on a check said without ``readings``; None reads the names ``readings`` carries.
    :return: The floor, lower case, with no closing stop.
    """
    if isinstance(clause, CostLower):
        return Said.of(f"{candidate} costs less per reply")
    if clause.reading is None:
        # The trials' own rate as the readings name it: the share answered where nothing graded can fail a trial.
        overall = next((rate for rate in readings.rates if rate.measure is None), None) if readings else None
        which = "pass rate" if overall is None else overall.name.removeprefix("the ")
        return Said.of(f"no {which} drops by more than ", _margin(clause.max_points), " points")
    return Said.of(
        f"no {reading_words(clause.reading, readings, check_names)} rate drops by more than ",
        _margin(clause.max_points),
        " points",
    )


def read_floor(floor: Floor, readings: FloorReadings, *, control: str, candidate: str) -> FloorVerdict:
    """Read ``floor`` on one candidate, rate by rate.

    :param floor: The floor.
    :param readings: The control's and the candidate's figures (:func:`floor_readings`).
    :param control: The control, by the name the page gives it, which a reason says.
    :param candidate: The candidate, likewise.
    :return: The floor's outcome, with each rate's and reasons naming the arms.
    """
    clause = floor.clause
    statement = floor_statement(clause, candidate=candidate, readings=readings)
    if isinstance(clause, CostLower):
        outcome, decision = _cost_floor(readings)
        reason = _floor_reason(decision, name="", control=control, candidate=candidate)
        return FloorVerdict(floor, outcome, decision, reason, statement, readings=readings)
    outcome, decision, rate, rates = _rate_floor(clause, readings, control, candidate)
    name = rate.name if rate is not None else reading_words(clause.reading, readings) if clause.reading else ""
    reason = _floor_reason(decision, name=name, control=control, candidate=candidate)
    return FloorVerdict(floor, outcome, decision, reason, statement, rate=rate, rates=rates, readings=readings)


def evaluate_floor(
    floor: Floor, readings: FloorReadings, *, arm: str, arm_label: str, control_label: str
) -> FloorStatus:
    """Whether one candidate breaks, holds or leaves unclear one floor: broken exactly where the floor's clause, read
    as a rule, would settle keep.

    Read at the nominal level with no correction (the module's rules): each rate's bounded interval is computed again
    from the family comparison's per-case values at :data:`~threetears.evals.analysis.stats.INTERVAL_LEVEL`.

    :param floor: The floor.
    :param readings: The control's and the candidate's figures on the floor's aspect (:func:`floor_readings`).
    :param arm: The candidate's variant key.
    :param arm_label: What a reader calls the candidate, which the reason names it by.
    :param control_label: What a reader calls the control, likewise.
    :return: The floor's status on the candidate, its interval in the floor's units (points of pass rate, or dollars
        per reply), the candidate minus the control.
    """
    verdict = read_floor(floor, readings, control=control_label, candidate=arm_label)
    margin = floor.clause.max_points if isinstance(floor.clause, RateDrop) else None
    worst = verdict.rate.worst_drop() if margin is not None and verdict.rate is not None else None
    return FloorStatus(
        margin=margin,
        worst_drop=worst,
        short_by=(
            worst - margin
            if verdict.outcome == "unclear" and worst is not None and margin is not None and worst > margin
            else None
        ),
        floor=floor.key,
        aspect=floor.aspect,
        arm=arm,
        arm_label=arm_label,
        status=verdict.outcome,
        reading=verdict.rate.reading() if verdict.rate is not None else None,
        interval=verdict.interval(),
        decision=verdict.decision,
        to_settle=_to_settle(verdict),
    )


def _to_settle(verdict: FloorVerdict) -> list[FloorRate]:
    """The rates a rerun must settle for the floor to be settled, as its status states them
    (:attr:`FloorStatus.to_settle`)."""
    lead, clause = verdict.rate, verdict.floor.clause
    if lead is None or not isinstance(clause, RateDrop) or verdict.decision.case in _CLAIMS_NOTHING:
        return []
    rates = [lead]
    if verdict.outcome == "unclear" and lead.change() > -clause.max_points:
        rates += [
            read.rate
            for read in verdict.rates
            if read.outcome == "unclear" and read.decision.case not in _CLAIMS_NOTHING and read.rate is not lead
        ]
    if len(rates) == 1 and lead.measure is None:
        return []
    return [
        FloorRate(reading=rate.reading(), change=rate.change(), cases=cases, case_spread=rate.case_spread())
        for rate in rates
        if (cases := rate.cases()) is not None
    ]


def _margin(points: float) -> SaidFigure:
    """A margin in points, as declared."""
    return SaidFigure(points, "margin")


def _compared_on(measure: str | None) -> str | None:
    """The measure a rate's figures are compared on, by the rate's measure key (a label's ``match`` as
    ``accuracy``); None for the trials' own."""
    return None if measure is None else _compared_as(measure)


def _points(measure: str | None, value: float, bound: Literal["lower", "upper"], margin: float) -> SaidFigure:
    """How far a rate's drop reaches, in points, unsigned, of the measure the rate is compared on, as the bound the
    sentence states it as (``at least`` a lower one, ``at most`` and ``as much as`` an upper one), against the margin
    the sentence compares it with, which its printed figure keeps on its side of."""
    return SaidFigure(value, "points", _compared_on(measure), bound=bound, margin=margin)


def _count(count: int) -> SaidFigure:
    """A count of passes, trials or cases, which the page states as it states any count."""
    return SaidFigure(count, "count")


def _of(passed: int, n: int) -> Said:
    """Passed of measured: ``14 of 60``."""
    return Said.of(_count(passed), " of ", _count(n))


def _change(measure: str | None, drop: float) -> SaidFigure:
    """A drop in points as a change: ``a drop of 92.7``, ``a gain of 35.5``, ``no change`` as its page spells it."""
    return SaidFigure(drop, "change", _compared_on(measure))


def _on_rate(rate: RateReading, case: _FloorCase, margin: float, *, named: bool) -> FloorDecision:
    """A decision on ``rate``, with its key and its counts, which every reason on a rate may state."""
    return FloorDecision(
        case=case,
        measure=rate.measure,
        judged=rate.judged,
        named=named,
        margin=margin,
        control_passed=rate.control_passed,
        control_n=rate.control_n,
        candidate_passed=rate.candidate_passed,
        candidate_n=rate.candidate_n,
    )


def _held_counts(decision: FloorDecision) -> tuple[int, int, int, int]:
    """The counts a decision's reason states, refused where the decision holds none.

    :raises ValueError: The decision's reason states counts it does not hold.
    """
    counts = (decision.control_passed, decision.control_n, decision.candidate_passed, decision.candidate_n)
    if None in counts:
        raise ValueError(f"a floor decision of case {decision.case!r} states counts, and this one holds none")
    return cast(tuple[int, int, int, int], counts)


def _stated(value: float | None, decision: FloorDecision, what: str) -> float:
    """One figure a decision's reason states, refused where the decision holds none.

    :raises ValueError: The decision lacks the figure its reason states.
    """
    if value is None:
        raise ValueError(f"a floor decision of case {decision.case!r} states its {what}, and this one holds none")
    return value


def _floor_reason(decision: FloorDecision, *, name: str, control: str, candidate: str) -> Said:
    """Why a floor stands as it does on one candidate, or one rate it reads does, in one plain sentence naming the
    arms, with its figures held as numbers for the page to spell: the one wording of a :class:`FloorDecision`, which a
    floor read in place (:func:`read_floor`) and one a campaign's readings stored (:meth:`FloorStatus.reason`) both
    say.

    :param decision: The reason, as facts.
    :param name: What the page calls what the reason is about (:func:`floor_subject`): the rate, or the reading a
        floor found unmeasured; unread for a reason that names neither.
    :param control: What the sentence calls the control.
    :param candidate: What it calls the candidate.
    :return: The reason, lower case, with no closing stop.
    :raises ValueError: The decision lacks a figure its reason states.
    """
    if decision.unknown_passes is not None:
        ours, theirs = decision.unknown_passes
        held_open = unknown_passes_said(
            control,
            candidate,
            unknown=(ours[0], theirs[0]),
            ran=(ours[1], theirs[1]),
            whole_pass=decision.measure is None,
        )
        known = decision.model_copy(update={"unknown_passes": None})
        return Said.of(_floor_reason(known, name=name, control=control, candidate=candidate), f": {held_open}")
    case = decision.case
    if case == "unfinished":
        return Said.of(unfinished_said(control, candidate, waits_on=decision.waits_on or (False, True)))
    if case == "late":
        return Said.of(f"nothing is claimed of {candidate} against {control}: {LATE_COMPARISON}")
    if case in _COST_REASONS:
        return _cost_reason(decision, control, candidate)
    if case == "unmeasured":
        return Said.of(
            "no pass rate was measured on both arms"
            if decision.reading is None
            else f"{name} was not measured on both arms"
        )
    if case == "uncounted":
        return Said.of("the usable cases were not counted on both arms")
    margin = _stated(decision.margin, decision, "margin")
    points = _margin(margin)
    measure = decision.measure
    drop = f"{candidate}'s drop on {name}" if decision.named else f"{candidate}'s drop"
    if case == "broken":
        least = _stated(decision.low, decision, "least drop")
        return Said.of(
            _counts(decision, name, control, candidate),
            ", a drop that exceeds the margin of ",
            points,
            " points on its whole interval (at least ",
            _points(measure, least, "lower", margin),
            ")",
        )
    if case == "held":
        most = decision.high
        at_most = (
            Said.of(" (it is at most ", _points(measure, most, "upper", margin), ")") if most and most > 0 else Said()
        )
        return Said.of(f"{drop} is shown to stay within ", points, " points", at_most)
    if case == "inseparable":
        return Said.of(f"{name} cannot separate the arms (", _both(decision, control, candidate), ")")
    past = Said.of(f"{drop} is past ", points, " points on the point estimate alone")
    unshown = Said.of(f"{drop} is not shown to stay within ", points, " points")
    if case in ("too_few_past", "too_few_unshown"):
        fewest = Said.of(
            _count(int(_stated(decision.fewest, decision, "fewest cases"))),
            f" cases are too few for the interval that would show it, which is estimated only from {_FLOOR} "
            "independent cases",
        )
        return Said.of(past if case == "too_few_past" else unshown, " (", fewest, ")")
    missing = f" (no interval was computed on {name})"
    if case == "past_uncomputed":
        return past + missing
    if case == "past_lost_trials":
        return past + " (the lost trials could still bring it within)"
    if case == "past_point_only":
        near, worst = _stated(decision.low, decision, "near end"), _stated(decision.high, decision, "far end")
        return Said.of(
            past, ", not on its interval (from ", _change(measure, near), " to ", _change(measure, worst), ")"
        )
    if case == "unshown_uncomputed":
        return unshown + missing
    if case == "unshown_reaches":
        worst = _stated(decision.high, decision, "worst drop")
        return Said.of(unshown, " (it could be as much as ", _points(measure, worst, "upper", margin), ")")
    return unshown + " (the lost trials could still take it past)"


def _counts(decision: FloorDecision, name: str, control: str, candidate: str) -> Said:
    """A rate's counts in words: ``v2 passed 14 of 60 to v1's 29``. The control's total is said only where it
    differs, and a rate other than the trials' own is named."""
    control_passed, control_n, candidate_passed, candidate_n = _held_counts(decision)
    theirs = _of(candidate_passed, candidate_n)
    ours = Said.of(_count(control_passed)) if control_n == candidate_n else _of(control_passed, control_n)
    passed = Said.of("passed ", theirs) if decision.measure is None else Said.of(f"passed {name} on ", theirs)
    return Said.of(f"{candidate} ", passed, f" to {control}'s ", ours)


def _both(decision: FloorDecision, control: str, candidate: str) -> Said:
    """What two arms that cannot be told apart each passed: ``both 0 of 18``, or each arm's where their totals
    differ."""
    control_passed, control_n, candidate_passed, candidate_n = _held_counts(decision)
    if control_n == candidate_n:
        return Said.of("both ", _of(control_passed, control_n))
    return Said.of(f"{candidate} ", _of(candidate_passed, candidate_n), f", {control} ", _of(control_passed, control_n))


#: The cases a cost floor's reason is one of.
_COST_REASONS: frozenset[str] = frozenset(
    {"cost_unmeasured", "cost_uncompared", "cost_too_few", "cost_alike", "cost_more", "cost_less", "cost_unseparated"}
)


def _cost_reason(decision: FloorDecision, control: str, candidate: str) -> Said:
    """A cost floor's reason in words."""
    case = decision.case
    if case == "cost_unmeasured":
        return Said.of("cost per reply was not measured on both arms")
    if case == "cost_uncompared":
        return Said.of("cost per reply was not compared: no case carries it on both arms")
    if case == "cost_too_few":
        return Said.of(
            _count(int(_stated(decision.fewest, decision, "fewest cases"))),
            " cases are too few for the interval that would show the cost either way, which is estimated only "
            f"from {_FLOOR} independent cases",
        )
    if case == "cost_alike":
        return Said.of("every case cost alike on both arms, so no interval on the cost difference exists")
    if case == "cost_more":
        return Said.of(f"{candidate} costs more per reply than {control} on the whole interval")
    if case == "cost_less":
        return Said.of(f"{candidate} costs less per reply than {control}")
    return Said.of("the cost difference did not separate")


def cost_held_note(statuses: Sequence[FloorStatus]) -> Said | None:
    """What a page says once of its cost floors read held: how many cases the claim rests on, and what that many
    cannot rule out. ``v2 costs less per reply, from 20 cases; a rare, very dear reply could be missed``.

    "Costs less" is a claim of safety read on the paired t interval over the cases' costs. Where a candidate is
    cheaper on every reply but a rare one that costs many times the rest (an agent that sometimes loops), a sample
    of a few dozen replies often holds no such reply, and nothing in it says one exists: with one reply in a
    hundred at eleven times the rest and the arms' mean costs equal, 31% of samples of 20 cases of 6 tries held
    none, and 64% of those read the floor held (20% in all, where the interval states 2.5%). No interval on those
    cases can know it, and a cap wide enough to hold such a reply leaves every cost comparison unclear, so the
    claim stands and says what it rests on (``docs/open-problems.md``).

    Only a floor read held says it. One read broken claims the candidate costs more, which a rare dear reply of
    the candidate's would only strengthen, and one left unclear claims nothing.

    :param statuses: A page's floor statuses (``CampaignReadings.floors``).
    :return: The sentence, with no closing stop, naming each arm a cost floor is read held for and the fewest
        cases among them; None where none is.
    """
    held = [status for status in statuses if status.status == "held" and status.decision.case == "cost_less"]
    if not held:
        return None
    arms = list(dict.fromkeys(status.arm_label for status in held))
    named = arms[0] if len(arms) == 1 else f"{', '.join(arms[:-1])} and {arms[-1]}"
    claim = f"{named} cost{'s' if len(arms) == 1 else ''} less per reply"
    counted = [status.decision.fewest for status in held if status.decision.fewest is not None]
    rests = "; a rare, very dear reply could be missed"
    if not counted:
        # Readings frozen before the count was kept with the claim.
        return Said.of(claim + rests)
    return Said.of(f"{claim}, from ", _count(min(counted)), " cases" + rests)


def floor_subject(
    decision: FloorDecision, bundle: AnalysisContextBundle, *, check_names: Mapping[str, str] | None = None
) -> str:
    """What a page calls what a floor's decision is about, read off the aspect's evidence when the page is rendered:
    the rate it decided on, named as :func:`floor_readings` names it (:func:`_rate_name`), or the reading a floor found
    unmeasured, as :func:`reading_words` names it.

    :param decision: The decision.
    :param bundle: The evidence of the floor's aspect.
    :param check_names: Each goal check's display name by its expression; None names a check by its expression, as
        code, as the campaign's readings read it.
    :return: The name.
    """
    if decision.case == "unmeasured" and decision.reading is not None:
        return reading_words(decision.reading, None, check_names)
    return _rate_name(bundle, decision.measure, judged=decision.judged, check_names=check_names)


def _verdict(
    rate: RateReading, outcome: FloorOutcome, decision: FloorDecision, control: str, candidate: str, fewest: int = 0
) -> RateVerdict:
    """One rate's verdict, its reason worded from its decision by :func:`_floor_reason`, the one wording."""
    if outcome == "unclear" and (held := rate.unknown) is not None:
        # Whether the trials whose pass is unknown are what keeps it open.
        if _rate_decision(rate.known(), fewest, decision.margin or 0.0, named=decision.named)[0] != "unclear":
            sides = ((held.control, held.control_ran), (held.contrast, held.contrast_ran))
            decision = decision.model_copy(update={"unknown_passes": sides})
    return RateVerdict(
        rate, outcome, decision, _floor_reason(decision, name=rate.name, control=control, candidate=candidate)
    )


def _rate_decision(rate: RateReading, fewest: int, margin: float, *, named: bool) -> tuple[FloorOutcome, FloorDecision]:
    """One rate a rate floor reads, in one of three states, read in this order: broken (its whole interval past the
    margin, over enough cases), then held (its interval within the margin, over enough cases and every run finished:
    ``unfinished`` where one has not, ``late`` where it came late), then unclear, whose
    reason is the first that applies: both arms passing every trial or none (it cannot separate them), too few cases
    for any interval, a drop past the margin on the point estimate alone, then a drop not shown within the margin.

    ``fewest`` is the fewer usable cases of the two arms; ``named`` names the rate in the reason, as every rate past
    the floor's first is.
    """
    on_rate = _on_rate(rate, "held", margin, named=named)

    def decided(case: _FloorCase, **figures: float) -> FloorDecision:
        return on_rate.model_copy(update={"case": case, **figures})

    least, most = rate.drop_bounds()
    near, worst = rate.least_drop(), rate.worst_drop()
    # A claim of no worse than the margin reads the interval a plan of looks tightens; one past it, the nominal one.
    shown_within = rate.held_worst_drop()
    floored = fewest >= _FLOOR
    if floored and near is not None and near > margin and least > margin:
        return "broken", decided("broken", low=min(near, least))
    if floored and shown_within is not None and shown_within <= margin and most <= margin:
        if rate.late:
            return "unclear", decided("late")
        if any(rate.waits_on):
            return "unclear", on_rate.model_copy(update={"case": "unfinished", "waits_on": rate.waits_on})
        return "held", decided("held", high=shown_within)
    past = rate.point_drop() > margin
    if rate.degenerate():
        return "unclear", decided("inseparable")
    if not floored:
        return "unclear", decided("too_few_past" if past else "too_few_unshown", fewest=fewest)
    if past:
        if near is None or worst is None:
            return "unclear", decided("past_uncomputed")
        if near > margin:
            return "unclear", decided("past_lost_trials")
        return "unclear", decided("past_point_only", low=near, high=worst)
    if shown_within is None:
        return "unclear", decided("unshown_uncomputed")
    if shown_within > margin:
        return "unclear", decided("unshown_reaches", high=shown_within)
    return "unclear", decided("unshown_lost_trials")


def _rate_verdict(
    rate: RateReading, fewest: int, margin: float, control: str, candidate: str, *, named: bool
) -> RateVerdict:
    """One rate a rate floor reads, read on its own (:func:`_rate_decision`), its reason in words naming the arms."""
    outcome, decision = _rate_decision(rate, fewest, margin, named=named)
    return _verdict(rate, outcome, decision, control, candidate, fewest)


def _rate_floor(
    clause: RateDrop, readings: FloorReadings, control: str, candidate: str
) -> tuple[FloorOutcome, FloorDecision, RateReading | None, tuple[RateVerdict, ...]]:
    """A rate floor: broken where a rate it reads is broken, held where every one is held, otherwise unclear.

    The floor's decision and deciding rate are the first broken; else the first left unclear whose point estimate is
    past the margin, the one nearest a regression; else the first left unclear; else, held, the one whose interval
    allows the largest drop, the reason naming no rate.
    """
    margin = clause.max_points
    rates = readings.read_by(clause)
    if not rates:
        return "unclear", FloorDecision(case="unmeasured", reading=clause.reading, margin=margin), None, ()
    if (fewest := readings.fewest_cases()) is None:
        uncounted = FloorDecision(case="uncounted", margin=margin)
        return (
            "unclear",
            uncounted,
            None,
            tuple(_verdict(rate, "unclear", uncounted, control, candidate) for rate in rates),
        )
    verdicts = tuple(
        _rate_verdict(rate, fewest, margin, control, candidate, named=rate is not rates[0]) for rate in rates
    )
    if broken := [verdict for verdict in verdicts if verdict.outcome == "broken"]:
        return "broken", broken[0].decision, broken[0].rate, verdicts
    if unclear := [verdict for verdict in verdicts if verdict.outcome == "unclear"]:
        lead = next((verdict for verdict in unclear if verdict.rate.point_drop() > margin), unclear[0])
        return "unclear", lead.decision, lead.rate, verdicts
    widest = max(rates, key=lambda rate: rate.held_worst_drop() or 0.0)
    held = _on_rate(widest, "held", margin, named=False).model_copy(update={"high": widest.held_worst_drop() or 0.0})
    return "held", held, widest, verdicts


def _cost_floor(readings: FloorReadings) -> tuple[FloorOutcome, FloorDecision]:
    """A cost floor, read on its own interval as a rate floor is: broken where the interval on the cost difference lies
    wholly above zero, held where it lies wholly below, each over enough cases, and held only once every run it reads has
    finished; otherwise unclear, saying why."""
    if readings.control_cost is None or readings.candidate_cost is None:
        return "unclear", FloorDecision(case="cost_unmeasured")
    if not readings.cost_compared:
        return "unclear", FloorDecision(case="cost_uncompared")
    fewest = readings.fewest_cases()
    if fewest is None:
        return "unclear", FloorDecision(case="uncounted")
    if fewest < _FLOOR:
        return "unclear", FloorDecision(case="cost_too_few", fewest=fewest)
    interval = readings.cost_interval
    if interval is None:
        return "unclear", FloorDecision(case="cost_alike")
    if interval[0] > 0:
        return "broken", FloorDecision(case="cost_more")
    # Cheaper is a claim of safety, read on the interval a plan of looks tightens.
    held = readings.cost_held_interval if readings.cost_held_interval is not None else interval
    if held[1] < 0:
        if readings.late:
            return "unclear", FloorDecision(case="late")
        if any(readings.waits_on):
            return "unclear", FloorDecision(case="unfinished", waits_on=readings.waits_on)
        return "held", FloorDecision(case="cost_less", fewest=fewest)
    return "unclear", FloorDecision(case="cost_unseparated")


def _answer_split(bundle: AnalysisContextBundle, *arms: str) -> bool:
    """Whether nothing is read for ``arms`` as arms on the bundle's aspect
    (:func:`~threetears.evals.analysis.cells.unread_arms`): one of them is split on a coordinate of its identity
    (the answering model, a host measure's definition), or the two were read under different definitions, or under
    none recorded, and so share no test setup."""
    return unread_arms(bundle.cells, *arms, definitions_moved=definitions_moved(bundle))


def definitions_moved(bundle: AnalysisContextBundle) -> bool:
    """Whether the bundle's runs were not all read under one recorded definition of each host measure, so that
    measure definitions are a dimension of its rig (named among its ``apparatus_confounds``)."""
    return any(confound.dimension == MEASURE_DEFINITIONS_DIMENSION for confound in bundle.apparatus_confounds)


def _floor_contrast(
    bundle: AnalysisContextBundle, reading: str, name: str, control: str, candidate: str
) -> FloorContrast | None:
    """The per-case values a floor reads for ``candidate`` against ``control`` on one reading, whatever the family
    compares: the first rig both ran under, in the bundle's order. None where the bundle carries none."""
    return next(
        (
            contrast
            for contrast in bundle.floor_contrasts
            if contrast.reading == reading
            and contrast.name == name
            and contrast.control.variant_key == control
            and contrast.contrast.variant_key == candidate
        ),
        None,
    )


def _contrast(
    bundle: AnalysisContextBundle, reading: str, name: str, control: str, candidate: str
) -> FamilyComparison | None:
    """The contrast of ``candidate`` against ``control`` on one reading, among those the aspect is decided on or its
    leads, carrying the per-case values a floor's interval is computed again from. None when neither tested it, or none
    carries them."""
    for family in bundle.multiple_comparisons.stated_families():
        for comparison in family.comparisons:
            if (
                comparison.reading == reading
                and comparison.name == name
                and comparison.control.variant_key == control
                and comparison.contrast.variant_key == candidate
                and comparison.case_values is not None
            ):
                return comparison
    return None


def _held(summary: MeasureSummary, passes_high: bool | None) -> int | None:
    """How many of a pass/fail reading's observations passed, counted on its better end.

    ``passes_high`` is the measure's orientation (:func:`~threetears.evals.kernel.metrics.rule_rates`), None for a
    measure a floor does not read. A boolean counts its true observations, a pass/fail scorer and a goal check (which
    reaches the bundle as a mean of 0s and 1s, higher passing) the mean times the observations, read only where that
    is whole; a lower-is-better measure passes on the rest. None for any other reading.
    """
    if goal_check_of(summary.name) is not None:
        passes_high = True
    if passes_high is None:
        return None
    if summary.rate is not None and summary.n_true is not None:
        ones: int | None = summary.n_true
    elif summary.mean is None or summary.n <= 0:
        return None
    else:
        count = summary.mean * summary.n
        ones = round(count) if abs(count - round(count)) <= 1e-6 else None
    if ones is None:
        return None
    return ones if passes_high else summary.n - ones


def _compared_as(name: str) -> str:
    """The measure a check's pass rate is compared on: a label's ``match`` as ``accuracy``, its mean, else itself.

    ``match`` has no merit axis, so no family compares it: ``accuracy``, which the engine derives from it one for one,
    carries the axis (:data:`~threetears.evals.kernel.metrics.ACCURACY_MEASURE`). A label check's rate therefore reads
    the ``accuracy`` contrast, over the same per-case values.
    """
    return ACCURACY_MEASURE if name == MATCH_MEASURE else name


def _turned(sides: tuple[list[float], list[float]]) -> tuple[list[float], list[float]]:
    """Two arms' shares per case with the other end better: ``1 - v`` for each."""
    ours, theirs = sides
    return [1.0 - v for v in ours], [1.0 - v for v in theirs]


def _read_on(
    rate: RateReading, comparison: FamilyComparison | FloorContrast | None, *, confidence: float
) -> RateReading:
    """``rate`` with what its contrast carries: its per-case values with higher better (each ``1 - v`` where lower is
    better, on the rate's 0-1 range), the same values with its unread trials at each end, turned with them, whether they
    are paired, and the bounded interval on them computed again at ``confidence``, uncorrected."""
    if comparison is None or comparison.case_values is None:
        return rate
    control, contrast = comparison.case_values
    unknown = comparison.unknown_passes
    if isinstance(comparison, FamilyComparison) and not comparison.higher_is_better:
        control, contrast = _turned((control, contrast))
        if unknown is not None:
            # The ends are named by which is better, so they keep their names: only their values turn.
            unknown = unknown.model_copy(
                update={"at_worst": _turned(unknown.at_worst), "at_best": _turned(unknown.at_best)}
            )
    paired = comparison.test == "paired"
    trials = comparison.case_trials if isinstance(comparison, FloorContrast) else None
    passes = comparison.case_passed if isinstance(comparison, FloorContrast) else None
    # Trials that do not line up with the shares they sit beside are none: no depth is read off them.
    if trials is not None and (len(trials[0]), len(trials[1])) != (len(control), len(contrast)):
        trials = passes = None
    read = replace(
        rate,
        samples=(tuple(control), tuple(contrast)),
        paired=paired,
        unknown=unknown,
        confidence=confidence,
        rig=comparison.control.apparatus_class_id,
        trials=None if trials is None else (tuple(trials[0]), tuple(trials[1])),
        passes=None if passes is None or trials is None else (tuple(passes[0]), tuple(passes[1])),
    )
    return replace(read, interval=read.interval_at(confidence))


def floor_readings(
    bundle: AnalysisContextBundle,
    control: str,
    candidate: str,
    *,
    confidence: float = INTERVAL_LEVEL,
    check_names: Mapping[str, str] | None = None,
) -> FloorReadings:
    """The figures a floor is read against for one candidate on the bundle's aspect, from the bundle alone.

    The pass rates are the readings :func:`~threetears.evals.kernel.metrics.reads_as_rate` names a rate, the one
    predicate a family contrast's interval reads too: every trial's, then each check's pass rate the arms' cells carry,
    counted on its better end (a goal check's and a pass/fail scorer's as its mean times its observations, a
    lower-is-better boolean's as its false count: :func:`_held` over :func:`~threetears.evals.kernel.metrics.rule_rates`, the list
    :func:`~threetears.evals.kernel.declaration.decision_readings` offers), then each pass/fail judged dimension on
    the capability axis, read the same way from its scores; each arm's lost trials are trials it could still add.
    Each rate carries the bounded interval computed again at ``confidence`` from its per-case values: the overall pass
    rate's from the bundle's ``floor_contrasts``, carried whatever the family compares, each check's from its family
    comparison, where the family compared it. Cost is each arm's cost per reply, with the t interval on the per-case
    costs ``floor_contrasts`` carries, at ``confidence``. Each arm carries its usable cases.

    Each rate is named by :func:`_rate_name`: a check's by its expression, as code, unless ``check_names`` is passed (a
    page passes its aspect's names for its checks, ``AnalysisContextBundle.named_checks``, a declared name else what it
    tests). The campaign's readings pass none and store no name at all: a floor's status holds its decision as facts
    (:class:`FloorDecision`), which a page words when it is rendered.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key.
    :param candidate: The candidate's variant key.
    :param confidence: The two-sided level every interval is read at: the nominal one for a floor; a campaign's
        readings pass the level their Holm step tests at.
    :param check_names: Each goal check's display name by its expression, which every rate, reason and floor sentence
        on a check names it by; None names each by its expression.
    :return: The readings; no rate where either arm is off the scoreboard, or where either holds a cell per answering
        model, or per definition of a host measure, on this aspect, or the two share no test setup because their
        definitions differ or are unrecorded (:func:`~threetears.evals.analysis.cells.unread_arms`): the arm has no one
        contrast against the other, and its counts pool the models its cells keep apart, so nothing is read for the
        arm and each cell's own contrast stands in the bundle.
    """
    boards = {board.variant_key: board for board in bundle.scoreboard}
    if control not in boards or candidate not in boards or _answer_split(bundle, control, candidate):
        return FloorReadings(rates=(), check_names=dict(check_names or {}))
    ours, theirs = boards[control], boards[candidate]
    rates = [_trials_rate(bundle, ours, theirs, confidence=confidence)]
    oriented = rule_rates(bundle.measure_catalog.values())
    measures: dict[str, dict[str, tuple[int, int]]] = {}
    for cell in bundle.cell_measures:
        for summary in cell.measures.measures:
            if not reads_as_rate("measure", summary.name, descriptor=bundle.measure_catalog.get(summary.name)):
                continue
            if (held := _held(summary, oriented.get(summary.name))) is None:
                continue
            # An arm over several rigs is counted over all of them, as its trials are.
            passed, n = measures.setdefault(summary.name, {}).get(cell.variant_key, (0, 0))
            measures[summary.name][cell.variant_key] = (passed + held, n + summary.n)
    for name, by_arm in sorted(measures.items()):
        if control in by_arm and candidate in by_arm:
            rates.append(
                _read_on(
                    RateReading(
                        _rate_name(bundle, name, check_names=check_names),
                        *by_arm[control],
                        *by_arm[candidate],
                        _could_add(ours, by_arm[control][1]),
                        _could_add(theirs, by_arm[candidate][1]),
                        measure=name,
                    ),
                    _contrast(bundle, "measure", _compared_as(name), control, candidate),
                    confidence=confidence,
                )
            )
    # A judged dimension on the pass/fail scale is a pass rate too: each score a 1 or a 0, its count the mean times
    # its scores. A boundary dimension is a guardrail, held on its own, never a floor's reading. A claim reading is no
    # pass rate, whatever its range: a share of a cell's claims or units ranks arms and decides no pass, floor or bar; nor
    # is a unit dimension's rate, a mean of per-cell shares of units.
    for judged in sorted(bundle.judged_measures, key=lambda measure: measure.name):
        read = any(rate.measure == judged.name for rate in rates)
        if (
            read
            or judged.instrument is not None
            or judged.unit_dim is not None
            or not reads_as_rate("judged", judged.name, value_range=judged.value_range)
            or judged.axis != "capability"
        ):
            continue
        counts: dict[str, tuple[int, int]] = {}
        for scored in judged.arms:
            count = scored.mean * scored.n if scored.mean is not None else None
            if count is None or abs(count - round(count)) > 1e-6:
                continue
            passed, n = counts.get(scored.variant_key, (0, 0))
            counts[scored.variant_key] = (passed + round(count), n + scored.n)
        if control in counts and candidate in counts:
            rates.append(
                _read_on(
                    RateReading(
                        _rate_name(bundle, judged.name, judged=True),
                        *counts[control],
                        *counts[candidate],
                        _could_add(ours, counts[control][1]),
                        _could_add(theirs, counts[candidate][1]),
                        measure=judged.name,
                        judged=True,
                    ),
                    _contrast(bundle, "judged", judged.name, control, candidate),
                    confidence=confidence,
                )
            )
    cost = _floor_contrast(bundle, "measure", FLOOR_COST_MEASURE, control, candidate)
    cost_interval = (
        None
        if cost is None
        else difference_interval(*cost.case_values, paired=cost.test == "paired", confidence=confidence)
    )
    # The looks the aspect's design plans: a claim that a candidate is no worse holds its tail over every one of them
    # whose size was fixed before its data (over planner-sized extends, not shown).
    planned = bundle.reading_scope.looks.planned if bundle.reading_scope.looks is not None else None
    held_at = looks_confidence(confidence, planned) if planned is not None and planned > 1 else None
    cost_held_interval = (
        None
        if cost is None or held_at is None
        else difference_interval(*cost.case_values, paired=cost.test == "paired", confidence=held_at)
    )
    rates = [_looked(bundle, rate, control, candidate) for rate in rates]
    return FloorReadings(
        rates=tuple(rates),
        control_cost=ours.reply_cost_usd,
        candidate_cost=theirs.reply_cost_usd,
        control_cases=ours.usable_cases,
        candidate_cases=theirs.usable_cases,
        cost_interval=cost_interval,
        cost_compared=cost is not None,
        confidence=confidence,
        check_names=dict(check_names or {}),
        cost_held_interval=cost_held_interval,
        cost_held_confidence=held_at,
        cost_cases=None if cost is None else min(len(side) for side in cost.case_values),
        waits_on=_waits_on(bundle, control, candidate),
        late=_came_late(bundle, control, candidate),
    )


def _rate_name(
    bundle: AnalysisContextBundle,
    measure: str | None,
    *,
    judged: bool = False,
    check_names: Mapping[str, str] | None = None,
) -> str:
    """A rate a floor reads, as every floor sentence names it: the one rule :func:`floor_readings` names its rates by
    and a page names a stored floor decision's rate by (:func:`floor_subject`), read off the aspect's evidence. The
    trials' own as ``the pass rate``; a judged dimension as :func:`~threetears.evals.analysis.style.judged_name`
    names it; a goal check by its expression, as code, unless ``check_names`` is passed (a page's names for its checks,
    ``AnalysisContextBundle.named_checks``); any other measure by the catalog's reader name, else its key in words.

    :param bundle: The aspect's evidence, whose catalog names a measure.
    :param measure: The rate's measure key, a judged dimension's id where ``judged``; None for the trials' own.
    :param judged: Whether ``measure`` is a judged dimension's id.
    :param check_names: Each goal check's display name by its expression; None names a check by its expression.
    :return: The name.
    """
    if measure is None:
        # Where nothing graded can fail a trial, a trial passes exactly when it was answered: the rate is that share.
        return "the pass rate" if holds_a_check(bundle) else "the share answered"
    if judged:
        return judged_name(measure)
    check = goal_check_of(measure)
    if check is not None and check_names is None:
        return code(check)
    descriptor = bundle.measure_catalog.get(measure)
    return measure_name(
        measure,
        descriptor.reader_name if descriptor is not None else None,
        declared=declared_check_name(check_names or {}, measure),
    )


def aspect_pass_rate(
    bundle: AnalysisContextBundle, control: str, candidate: str, *, confidence: float = INTERVAL_LEVEL
) -> RateReading | None:
    """The aspect's overall pass rate on one candidate against the control: every usable trial's, with the per-case
    shares its family compared, which a campaign's readings test across aspects.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key.
    :param candidate: The candidate's variant key.
    :param confidence: The two-sided level its interval is read at; the nominal one by default.
    :return: The rate, its bounded interval at ``confidence`` and the per-case shares it read (:class:`RateReading`),
        from the bundle's ``floor_contrasts`` whatever the family compares; its ``samples`` and ``interval`` None only
        where a side has fewer than two cases with a usable trial, or no control resolved. None where either arm is
        off the scoreboard, or is not read as one arm against the other on this aspect (as :func:`floor_readings` withholds).
    """
    boards = {board.variant_key: board for board in bundle.scoreboard}
    if control not in boards or candidate not in boards or _answer_split(bundle, control, candidate):
        return None
    return _trials_rate(bundle, boards[control], boards[candidate], confidence=confidence)


def margin_reading(
    readings: FloorReadings,
    rate: RateReading,
    *,
    parts: int | None,
    aspect: str,
    margin: float,
    control: str,
    candidate: str,
) -> FloorVerdict:
    """The pass rate read against the drop the aspect accepts, by the test a floor is read by (:func:`read_floor` on
    :class:`~threetears.evals.kernel.declaration.RateDrop`), on ``rate`` alone. The one reading that says a drop is inside
    the margin (``held``): a change's row, a tie on the pass rate, the verdict stored and the gate each take it, so no two
    of them can disagree.

    **The claim pays for its looks**, as a call of better or worse does: it is read at
    :func:`~threetears.evals.analysis.significance.looks_confidence` over ``parts``, and never past the last look planned. A
    floor declared on
    the pass rate at the same points is read at one level at every look with no plan, so it may be held where this is still
    open, and is never open where this is inside. A drop shown past the margin is read at the nominal level, and warns at
    every look. A quick comparison's question is read on its bet's own interval (:class:`PassBet`).

    :param readings: The candidate's floor readings, whose usable cases the floor reads.
    :param rate: The pass rate, on the interval the claim is read on (:class:`PassBet`).
    :param parts: How many looks the claim shares its error with; None past the last look planned.
    :param aspect: The aspect's label.
    :param margin: The margin, in points.
    :param control: What the reason calls the control.
    :param candidate: What the reason calls the candidate.
    :return: The verdict: ``broken``, ``held`` or ``unclear``, and why.
    """
    floor = Floor(aspect=aspect, clause=RateDrop(max_points=margin))
    alone = replace(readings, rates=(replace(rate, looks=parts),))
    read = read_floor(floor, alone, control=control, candidate=candidate)
    if parts is not None or read.outcome == "broken":
        return read
    spent = f"{candidate}'s drop is not read against the margin past the last look planned"
    return replace(read, outcome="unclear", reason=Said.of(spent))


def margin_held(bundle: AnalysisContextBundle, control: str, candidate: str) -> bool:
    """Whether the candidate's pass rate is shown no worse than the control's by more than the aspect's declared
    margin (the declaration the bundle carries, the aspect's a change's row reads): the reading a
    change's row calls ``within_margin`` (:func:`margin_reading`), on the pass rate alone, every other floor reading
    left uncomputed. False with no margin declared, no interval to read, or past the last look planned.

    :param bundle: The aspect's evidence, whose declaration holds the margin.
    :param control: The control's variant key.
    :param candidate: The candidate's variant key.
    :return: True where the drop is shown inside it.
    """
    margin = bundle.declared.margin if bundle.declared is not None else None
    if margin is None:
        return False
    boards = {board.variant_key: board for board in bundle.scoreboard}
    if control not in boards or candidate not in boards or _answer_split(bundle, control, candidate):
        return False
    ours, theirs = boards[control], boards[candidate]
    rate = _looked(bundle, _trials_rate(bundle, ours, theirs, confidence=INTERVAL_LEVEL), control, candidate)
    if rate.interval is None:
        return False
    bet = pass_bet(bundle, control, candidate)
    if bet is not None:
        if bet.within_margin:
            return True
        rate = bet.against_a_margin(rate)
    verdict = margin_reading(
        FloorReadings(rates=(rate,), control_cases=ours.usable_cases, candidate_cases=theirs.usable_cases),
        rate,
        parts=margin_parts(bundle) if bet is None else 1,
        aspect=bundle.aspect,
        margin=margin,
        control=control,
        candidate=candidate,
    )
    return verdict.outcome == "held"


class PassBet(NamedTuple):
    """A quick comparison's pass rate on one arm, as its bet read it, with the family it was read in (:func:`pass_bet`)."""

    family: ComparisonFamily
    comparison: FamilyComparison

    @property
    def within_margin(self) -> bool:
        """Whether the question the comparison asks is answered inside its margin on this row: shown no worse than the margin,
        or called better, which is no worse at all."""
        one = self.comparison
        return one.verdict in ("equivalent", "improved") or bool(one.within_margin)

    def against_a_margin(self, rate: RateReading) -> RateReading:
        """``rate`` on the interval a margin is read on, which holds however often the comparison is read: the bet's that
        leans to neither side, or for an arm called better the one that calls it. No interval where the cases disagree on
        that test."""
        family, one = self
        if one.verdict == "improved":
            return replace(rate, interval=one.interval, confidence=one.interval_level or family.interval_level)
        held = one.bounded_interval if interval_holds(one.bounded_interval, one.delta) else None
        return replace(rate, interval=held, confidence=family.bounded_level or family.interval_level)


def pass_bet(bundle: AnalysisContextBundle, control: str, candidate: str) -> PassBet | None:
    """A candidate's pass rate as a quick comparison's bet reads it. A question's verdict, advice, gate and exit code are the
    bet's, so what every page says of the pass rate is too.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key.
    :param candidate: The candidate's variant key.
    :return: The reading; None on a campaign, which calls its comparisons together, and whose margin pays for its looks
        (:func:`margin_parts`).
    """
    for family in bundle.multiple_comparisons.families:
        for one in family.comparisons:
            sides = one.control.variant_key, one.contrast.variant_key
            read = one.evidence_better is not None and (one.reading == "trial" or one.whole_pass)
            if read and sides == (control, candidate):
                return PassBet(family, one)
    return None


def margin_parts(bundle: AnalysisContextBundle) -> int | None:
    """How many looks a claim that an aspect's pass rate stays inside the margin it accepts shares its error with, at the
    look its evidence is read at (:func:`~threetears.evals.analysis.significance.look_parts`).

    :param bundle: The aspect's evidence, whose looks it holds.
    :return: The parts; None past the last look planned.
    """
    looks = bundle.reading_scope.looks
    return look_parts(None, None) if looks is None else look_parts(looks.planned, looks.taken)


def _could_add(board: ArmScoreboard, read: int) -> int:
    """How many lost trials could still add to one check's rate, read on ``read`` of the arm's: every one the setup
    lost, and of those lost for want of a pass check alone (``pass_unread``), whose other checks count as read, only as
    many as this check has no reading of."""
    unread = board.lost.get("pass_unread", 0)
    setup = sum(board.lost.values()) - unread
    return setup + min(unread, max(0, board.ran - setup - read))


def _looked(bundle: AnalysisContextBundle, rate: RateReading, control: str, candidate: str) -> RateReading:
    """``rate`` under the looks the aspect's design plans, the runs it waits for and whether its comparison came late: a claim that a candidate is no worse
    holds its tail over every planned look whose size was fixed before its data (over planner-sized extends, not shown),
    and is made only once every run it reads has finished."""
    planned = bundle.reading_scope.looks.planned if bundle.reading_scope.looks is not None else None
    return replace(
        rate,
        looks=planned if planned is not None and planned > 1 else None,
        waits_on=_waits_on(bundle, control, candidate),
        late=_came_late(bundle, control, candidate),
    )


def _waits_on(bundle: AnalysisContextBundle, control: str, candidate: str) -> tuple[bool, bool]:
    """Whether a run of each arm's on the aspect has trials to come."""
    counted = bundle.versions_counted
    return (False, False) if counted is None else counted.waits_on(control, candidate)


def _came_late(bundle: AnalysisContextBundle, control: str, candidate: str) -> bool:
    """Whether either arm came to the aspect after the campaign's first comparison could be read, under a plan of looks."""
    counted = bundle.versions_counted
    return counted is not None and bool({control, candidate} & set(counted.late))


def _trials_rate(
    bundle: AnalysisContextBundle, ours: ArmScoreboard, theirs: ArmScoreboard, *, confidence: float
) -> RateReading:
    """The overall pass rate of a candidate's scoreboard entry (``theirs``) against the control's (``ours``): the
    first rate :func:`floor_readings` reads, and the one :func:`aspect_pass_rate` reads alone."""
    return _read_on(
        RateReading(
            _rate_name(bundle, None),
            ours.passed,
            ours.usable,
            theirs.passed,
            theirs.usable,
            sum(ours.lost.values()),
            sum(theirs.lost.values()),
        ),
        _floor_contrast(bundle, "trial", TRIAL_PASS_NAME, ours.variant_key, theirs.variant_key),
        confidence=confidence,
    )


def control_cannot_show(
    bundle: AnalysisContextBundle,
    control: str,
    candidates: Sequence[str],
    *,
    margin: float | None,
    passed: int,
    trials: int,
) -> tuple[Literal["drop", "gain"], ...]:
    """What no candidate's pass rate can show against the control on one aspect, whatever it does: the one rule the
    page's scorecard marks and the writer's view flags.

    A drop is read on per-case shares, so whether one past the margin can show is decided on them: the largest drop a
    candidate's values allow is the mean of the control's shares it reads, and where that is at or below the margin
    for every candidate read on shares, no drop can pass it. Shares and trials differ where cases ran an uneven number
    of usable trials, so the trial rate alone would flag a control that can still show a drop. At 100% of its trials
    every share is one, and no gain can show.

    :param bundle: The aspect's evidence.
    :param control: The control's variant key.
    :param candidates: Each candidate's variant key read against it on the aspect.
    :param margin: The aspect's margin in points, 0 where a superiority question reads the drop against zero; None
        where no drop is read against one.
    :param passed: The trials the control passed.
    :param trials: The trials the control was measured on.
    :return: ``drop``, ``gain``, both or neither, in that order; neither where the control has no trial.
    """
    if not trials:
        return ()
    bounds: list[Literal["drop", "gain"]] = []
    if margin is not None:
        rates = [aspect_pass_rate(bundle, control, candidate) for candidate in candidates]
        shares = [
            100 * sum(rate.samples[0]) / len(rate.samples[0]) for rate in rates if rate is not None and rate.samples
        ]
        if shares and all(share <= margin for share in shares):
            bounds.append("drop")
    if passed == trials:
        bounds.append("gain")
    return tuple(bounds)


# =============================================================================
# The cases that would show a floor holds, four reruns in five
# =============================================================================

#: How a projection says what showing a floor holds needs on one side of the question: ``more`` cases than the run
#: had (``cases`` of them), ``enough`` (a rerun of the run's own ``cases`` would), ``lost`` (the interval already clears and only the
#: lost trials keep the drop from being shown within the margin), ``never`` (no number of cases would), or ``beyond``
#: (more than ``cases``, the most a plan names).
NeedKind = Literal["more", "enough", "lost", "unread", "never", "beyond", "disagree"]

#: Each kind's rank when two floors are needed together: the one needing more decides.
_NEED_RANK: dict[str, int] = {"enough": 0, "lost": 1, "more": 2, "beyond": 3, "unread": 4, "never": 5, "disagree": 6}


@dataclass(frozen=True)
class CasesNeeded:
    """What showing a floor holds needs on one side of the question (:data:`NeedKind`), and the cases that says.
    ``least`` marks a ``more`` read on cases that all read alike: the fewest that could show it, no share of reruns
    promised, since nothing says how far new cases will vary."""

    kind: NeedKind
    cases: int = 0
    least: Annotated[bool, Field(exclude_if=lambda value: not value)] = False

    def most(self, other: CasesNeeded) -> CasesNeeded:
        """The more demanding of the two, as showing both reads them."""
        return max(self, other, key=lambda need: (_NEED_RANK[need.kind], need.cases, need.least))


@dataclass(frozen=True)
class SampleProjection:
    """The independent cases that would show an unclear floor holds (:func:`floor_projection`), or that would settle an
    aspect's pass rate against its margin (:func:`project_rate`).

    **What a count promises.** If the truth is what its side of the question assumes, four fresh runs in five of that
    many cases show it (:data:`~threetears.evals.analysis.separation.POWER`), each read once by the test that reads the
    claim, at the level that test reads it at. It is the whole of a run, not the cases to add. A count marked
    ``least`` promises none (:class:`CasesNeeded`).

    **Only holding is projected.** A floor shown broken has already warned; more cases are what would show an unclear
    one holds, so that is the one reading they can change.

    ``cases`` is the usable cases a run of today's size holds: those both arms ran where they pair, else the fewer of
    the two arms' (:meth:`FloorReadings.run_cases`). ``if_none`` is what holding
    needs if the arms truly do not differ, the optimistic bound; ``if_observed`` the same if they differ as the run
    observed. A count is always more than ``cases`` and at least the case floor: one the run already reaches is
    ``enough``, or ``lost`` where the interval clears and only the lost trials stand in the way. Where the interval over
    the trials that were read clears, and only those that were not keep it open, both sides are ``unread``: no number of
    cases shows it until the checks are recorded. ``per_case_usd`` is
    what one case costs over the two arms compared (:func:`case_cost_usd`), None where unpriced. A count is of cases:
    repeats of a case narrow an interval far less than new cases, and none is counted. ``new_campaign`` says the claim can
    be read only in a new campaign, so every case counted is new: an aspect's margin whose campaign has no look left, or
    whose control or question was set after its results. A floor is read whatever looks were planned.
    """

    cases: int
    if_none: CasesNeeded
    if_observed: CasesNeeded
    per_case_usd: float | None = None
    new_campaign: Annotated[bool, Field(exclude_if=lambda value: not value)] = False

    def cost(self, need: CasesNeeded) -> float | None:
        """What running the cases ``need`` counts over the two arms costs; None where unpriced or it counts none."""
        if need.kind != "more" or self.per_case_usd is None:
            return None
        return need.cases * self.per_case_usd

    def counts(self) -> tuple[int, ...]:
        """The case counts it states, fewest first: each ``more`` count and each ``beyond`` cap."""
        return tuple(
            sorted({need.cases for need in (self.if_none, self.if_observed) if need.kind in ("more", "beyond")})
        )

    def joined(self, other: SampleProjection) -> SampleProjection:
        """This and ``other`` both shown, as showing two floors hold reads them: the more demanding of each."""
        return SampleProjection(
            cases=min(self.cases, other.cases),
            if_none=self.if_none.most(other.if_none),
            if_observed=self.if_observed.most(other.if_observed),
            per_case_usd=self.per_case_usd,
        )


def _needed(found: int | None, cases: int, *, cap: int = PROJECTION_CASE_CAP, least: bool = False) -> CasesNeeded:
    """A count found by a search as what holding needs: more than this run's ``cases``, at least the floor."""
    if found is None:
        return CasesNeeded("never")
    if found > cap:
        return CasesNeeded("beyond", cap)
    if found <= cases and cases >= _FLOOR:
        return CasesNeeded("enough", cases)
    return CasesNeeded("more", max(found, _FLOOR, cases + 1), least)


def project_sample(
    *,
    half_width: float,
    cases: int,
    margin: float,
    observed: float,
    confidence: float = INTERVAL_LEVEL,
    per_case_usd: float | None = None,
) -> SampleProjection:
    """The cases a t interval needs to show a floor holds in four reruns of five, if the arms do not differ and if they
    differ as observed, scaled as ``1/√n`` (:func:`~threetears.evals.analysis.stats.cases_to_clear`): a cost floor's.

    Every figure is on the floor's worse side and in one unit: ``observed`` is the observed difference toward worse
    (the cost an arm adds per reply), ``margin`` how far the true difference may go that way with the floor still
    holding (zero for cost), and ``half_width`` how far the interval reaches past ``observed`` on that side. A rerun's
    own difference falls either side of the truth, so an interval that only just fits clears in half of them; four in
    five need room for the half-width and :data:`~threetears.evals.analysis.separation.POWER`'s quantile of the
    difference's own error beside it. The error is read off the half-width at its level and today's cases. A rate
    floor reads the bounded interval, which narrows faster than this: :func:`project_rate` sizes it.

    :param half_width: How far the interval reaches past the observed difference on the worse side, at least 0.
    :param cases: The independent cases the interval was read over, at least 1.
    :param margin: The worst true difference with which the floor still holds.
    :param observed: The observed difference toward worse.
    :param confidence: The two-sided level the interval was read at.
    :param per_case_usd: What one case costs over the two arms; None where unpriced.
    :return: The projection.
    :raises ValueError: As :func:`~threetears.evals.analysis.stats.cases_to_clear`.
    """
    luck = NormalDist().inv_cdf(POWER) / t_critical_two_sided(confidence, max(1, cases - 1))
    reach = half_width * (1 + luck)
    return SampleProjection(
        cases=cases,
        if_none=_needed(cases_to_clear(reach, cases, margin), cases),
        if_observed=_needed(cases_to_clear(reach, cases, margin - observed), cases),
        per_case_usd=per_case_usd,
    )


#: How near the margin, in points, a change reads as on it: a distance of rounding, which no number of cases settles.
#: Wider than the sizing rule's own (``separation``), so a change that rule finds on its line never reaches it.
_ON_THE_MARGIN = 1e-6


def project_rate(
    rate: RateReading, *, cases: int, margin: float, per_case_usd: float | None = None, rerun_looks: int | None = None
) -> SampleProjection | None:
    """The cases that would show one rate within a margin (a floor's, or an aspect's) in four reruns of five, if the
    arms do not differ and if they differ as observed.

    Sized by the one rule every size of a pass rate is
    (:func:`~threetears.evals.analysis.separation.reading_cases_to_settle`), from the spread of one case's change where
    the arms pair by case (:meth:`RateReading.case_spread`), else from the control's own rate, and at the level the
    rate's ``held`` is read at: the rate's own (``RateReading.confidence``), or under a plan of looks the tighter one
    (:func:`~threetears.evals.analysis.significance.looks_confidence`). So the count here is the one a
    ``settle.margin.`` or ``settle.floor.`` key states for the same reading. Where every case reads alike that key
    refuses a size, and the count is the one its refusal names, marked ``least``. Where the interval already keeps the
    drop within the margin and the floor is met, only the lost trials kept it open (``lost``); where it does so over the
    trials that were read alone, only the others did (``unread``, on both sides), and no count is given. A count assumes
    a rerun loses no trial and reads each on every check, since a claim within a margin holds every lost one, and every
    unread one, against the candidate.

    :param rate: One rate read and left unclear.
    :param cases: The usable cases a run of today's size holds, each arm (:meth:`FloorReadings.run_cases`): where the
        rate is one only some of them carry, a count is the run that holds enough of those.
    :param margin: The margin, in points.
    :param per_case_usd: What one case costs over the two arms; None where unpriced.
    :param rerun_looks: How many looks the rerun's claim shares its error with, where that is not ``rate.looks``: with no
        plan each look allows for one more than the last
        (:func:`~threetears.evals.analysis.separation.margin_rerun_parts`).
    :return: The projection; None where the rate carries no per-case values or no level to read them at.
    """
    read_on = rate.cases()
    if rate.samples is None or rate.confidence is None or read_on is None or read_on < 2:
        return None
    level = looks_confidence(rate.confidence, rerun_looks or rate.looks)
    spread = rate.case_spread()
    run = max(cases, read_on)

    def needed(change: float) -> CasesNeeded:
        """What showing a true change of ``change`` points within the margin needs."""
        if margin + change <= _ON_THE_MARGIN:
            return CasesNeeded("never")
        least = False
        try:
            found = reading_cases_to_settle(
                spread,
                change,
                -margin,
                level,
                sided=2,
                power=POWER,
                rate=100 * rate.control_passed / rate.control_n if rate.control_n else None,
            )
        except PastAnyPlan:
            return CasesNeeded("beyond", PROJECTION_CASE_CAP)
        except EveryCaseAlike as alike:
            found, least = alike.fewest, True
        return _needed(math.ceil(found * run / read_on), run, least=least)

    held = rate.held_worst_drop()
    alone = rate.known().held_worst_drop() if rate.unknown is not None else None
    if alone is not None and alone <= margin < (math.inf if held is None else held) and run >= _FLOOR:
        unread = CasesNeeded("unread")
        return SampleProjection(cases=run, if_none=unread, if_observed=unread, per_case_usd=per_case_usd)
    observed = needed(rate.change())
    if held is not None and held <= margin and run >= _FLOOR:
        observed = CasesNeeded("lost")
    elif observed.kind == "enough":
        # A run of these cases would show it four times in five, and this one did not: a rerun is of more than these.
        observed = CasesNeeded("more", run + 1, spread == 0)
    return SampleProjection(cases=run, if_none=needed(0.0), if_observed=observed, per_case_usd=per_case_usd)


def _clears_repeated(rate: RateReading, room: float, level: float) -> tuple[int, int | None]:
    """The most cases searched, and the fewest at which the rate's interval at ``level``, on this run's own cases
    repeated, reaches no further than ``room`` points below its estimate
    (:func:`~threetears.evals.analysis.stats.bounded_cases_to_clear`).

    An unpaired rate's interval is read over each arm's cases apart, at a cost in proportion to them, so its search
    stops sooner and coarser: at :data:`~threetears.evals.analysis.stats.UNPAIRED_PROJECTION_CAP`, or four times the
    cases observed where that is more, so it always reads past what the run held."""
    assert rate.samples is not None
    control, contrast = rate.samples
    observed = max(len(control), len(contrast))
    cap = PROJECTION_CASE_CAP if rate.paired else max(UNPAIRED_PROJECTION_CAP, 4 * observed)
    return cap, bounded_cases_to_clear(
        control,
        contrast,
        paired=rate.paired,
        value_range=_RATE_RANGE,
        confidence=level,
        room=room / 100,
        cap=cap,
        resolution=0.0 if rate.paired else UNPAIRED_PROJECTION_RESOLUTION,
    )


def project_rate_by_repeats(rate: RateReading, *, cases: int, margin: float) -> SampleProjection | None:
    """A rate's projection as it was before its counts promised a share of reruns: the cases at which the interval on
    this run's own cases, repeated, clears the margin, which about half of reruns that size do.

    Read for one thing alone: a version 3 campaign fingerprint digests the readings it was taken over, this projection
    with them, so what was stored under one still matches the same evidence. No page and no reading states it.

    :param rate: One rate read and left unclear.
    :param cases: The fewer usable cases of the two arms.
    :param margin: The margin, in points.
    :return: The projection, unpriced; None where the rate carries no per-case values or no level to read them at.
    """
    if rate.samples is None or rate.confidence is None or min(len(side) for side in rate.samples) < 2:
        return None
    level = looks_confidence(rate.confidence, rate.looks)

    def needed(room: float) -> CasesNeeded:
        cap, found = _clears_repeated(rate, room, level)
        return _needed(found, cases, cap=cap)

    observed = needed(margin + rate.change())
    if observed.kind == "enough":
        observed = CasesNeeded("lost")
    return SampleProjection(cases=cases, if_none=needed(margin), if_observed=observed)


def case_cost_usd(bundle: AnalysisContextBundle, arms: Sequence[str]) -> float | None:
    """What one more case costs over the two arms a reading compares, each run as often as today: each arm's test cost
    (every role's, the judging with the rest) over the cases it ran, as a ``settle.`` key prices a rerun.

    :param bundle: The aspect's evidence.
    :param arms: The arms a rerun runs, by variant key.
    :return: The cost in US dollars; None where an arm ran no case there, went unpriced, or had only some of its calls
        priced.
    """
    boards = {board.variant_key: board for board in bundle.scoreboard}
    total = 0.0
    for arm in arms:
        board = boards.get(arm)
        if board is None or board.test_cost_usd is None or not board.cases:
            return None
        pricing = board.pricing
        if pricing is not None and pricing.calls is not None and (pricing.priced_calls or 0) < pricing.calls:
            return None
        total += board.test_cost_usd / board.cases
    return total


def floor_projection(verdict: FloorVerdict, *, per_case_usd: float | None = None) -> SampleProjection | None:
    """The cases that would show one unclear floor holds, from the interval the floor was read on.

    A rate floor reads each rate it left unclear through :func:`project_rate` and needs the most any of them needs:
    four reruns in five show that rate held, and somewhat fewer show several open rates held at once. A cost floor
    reads the cost contrast's t interval, scaled
    (:func:`project_sample`), its midpoint the observed difference and its margin zero, so arms that do not differ are
    never shown cheaper.

    :param verdict: The floor as read on one candidate.
    :param per_case_usd: What one case costs over the two arms (:func:`case_cost_usd`); None where unpriced.
    :return: The projection; None for a floor broken or held, and where the cases were not counted or a rate it left
        unclear carries nothing to project from.
    """
    readings = verdict.readings
    fewest = readings.fewest_cases() if readings is not None else None
    if verdict.outcome != "unclear" or readings is None or fewest is None or fewest < 1:
        return None
    if verdict.decision.case in _CLAIMS_NOTHING:
        # What it waits for is a run already launched, and a comparison that came late stays so: no count of cases answers it.
        return None
    clause = verdict.floor.clause
    if isinstance(clause, CostLower):
        if readings.cost_interval is None:
            return None
        # The interval the floor is held on: under a plan of looks the tighter one, so the cases projected are the
        # ones that lift the claim at the level it is read at, as a rate's are (project_rate).
        (low, high), level = readings.cost_interval, readings.confidence
        if readings.cost_held_interval is not None:
            (low, high), level = readings.cost_held_interval, readings.cost_held_confidence or level
        return project_sample(
            half_width=(high - low) / 2,
            cases=readings.cost_cases or fewest,
            margin=0.0,
            observed=(low + high) / 2,
            confidence=level,
            per_case_usd=per_case_usd,
        )
    found = rate_projections(verdict, per_case_usd=per_case_usd)
    return None if found is None else reduce(SampleProjection.joined, (projection for _, projection in found))


def rate_projections(
    verdict: FloorVerdict, *, per_case_usd: float | None = None
) -> tuple[tuple[RateVerdict, SampleProjection], ...] | None:
    """Each rate an unclear rate floor left unclear, with the cases that would show it holds: what
    :func:`floor_projection` joins into the floor's count, so a reader naming the rate that decides the count reads the
    very projections the count is made of.

    :param verdict: The floor as read on one candidate.
    :param per_case_usd: What one case costs over the two arms (:func:`case_cost_usd`); None where unpriced.
    :return: Each unclear rate and its projection, in the floor's order; None for a floor broken or held, a cost
        floor, where the cases were not counted, where no rate is unclear, and where any unclear rate carries nothing
        to project from (so the floor has no count).
    """
    readings = verdict.readings
    run_cases = readings.run_cases() if readings is not None else None
    clause = verdict.floor.clause
    if verdict.outcome != "unclear" or not run_cases or not isinstance(clause, RateDrop):
        return None
    found = [
        (read, project_rate(read.rate, cases=run_cases, margin=clause.max_points, per_case_usd=per_case_usd))
        for read in verdict.rates
        if read.outcome == "unclear" and read.decision.case not in _CLAIMS_NOTHING
    ]
    projected = tuple((read, projection) for read, projection in found if projection is not None)
    if not projected or len(projected) < len(found):
        return None
    return projected


def floors_projection(
    verdicts: Sequence[FloorVerdict], *, per_case_usd: float | None = None
) -> SampleProjection | None:
    """The cases that would show every unclear floor on one candidate holds: the most any of them needs
    (:func:`floor_projection`).

    :param verdicts: The floors as read on one candidate.
    :param per_case_usd: What one case costs over the two arms; None where unpriced.
    :return: The projection; None where no floor is unclear, or one left unclear cannot be projected.
    """
    found = [
        floor_projection(verdict, per_case_usd=per_case_usd) for verdict in verdicts if verdict.outcome == "unclear"
    ]
    projections = [projection for projection in found if projection is not None]
    if not projections or len(projections) < len(found):
        return None
    return reduce(SampleProjection.joined, projections)


__all__ = [
    "CasesNeeded",
    "FloorDecision",
    "FloorOutcome",
    "FloorReadings",
    "FloorVerdict",
    "margin_held",
    "PassBet",
    "pass_bet",
    "margin_parts",
    "margin_reading",
    "NeedKind",
    "project_rate_by_repeats",
    "RateReading",
    "RateVerdict",
    "SampleProjection",
    "aspect_pass_rate",
    "case_cost_usd",
    "control_cannot_show",
    "cost_held_note",
    "definitions_moved",
    "evaluate_floor",
    "floor_projection",
    "floor_readings",
    "floor_statement",
    "floors_projection",
    "project_rate",
    "project_sample",
    "rate_projections",
    "floor_subject",
    "read_floor",
    "reading_words",
]
