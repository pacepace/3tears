"""What code reads off a campaign, aspect by aspect, by its kind: a change's candidates against the control and its
floors, a choice's pairs of arms, a measurement's measures, and every arm against every absolute bar.

Code reports, the writer recommends, a person decides. This is the report, and what it holds depends on the
campaign's kind, which its arms decide (:func:`campaign_kind`) and nothing declares:

- **A change** (a control and its candidates): per aspect and candidate, the change in pass rate against the control
  and whether it is **shown better**, **shown worse**, **no worse than the margin** or **unclear**; per floor and
  candidate, whether it is broken, held or unclear; and for an unclear reading, the cases that would settle it.
- **A choice** (two or more arms, no control): per aspect, every pair of arms, the difference between them and which
  is **shown ahead**, if either; one family over every pair × aspect, since a pair has no direction.
- **A measurement** (one arm): each aspect's measures for that arm, each with its interval; nothing is compared.

Every kind reads each arm against each absolute bar, as the aspect's bundle adjudicated it. The writer's
recommendation and the person's call both read the report, and neither can change it.

The sections below are a change's; a choice's pairs are read by the same step-down over one family.

**One family per candidate across its aspects, two directions.** Each candidate's rows, one per aspect, are tested
as one family at the campaign's α, separately for gains and for drops: a gain is the change tested against zero, a
drop the change tested against the aspect's margin. **The question's type decides the margin**: a question asked with
no margin is a superiority question, its drop tested against zero as its gain is, so its row reads shown better, shown
worse or neither (the page then says how likely luck is, or that they are undecided); a question with a margin is a non-inferiority
question, its drop tested against the margin its author declared; an aspect asked nothing (every reading a lead) with
no margin tests no drop. Each direction's claims are one-sided, read off a two-sided
interval, so each errs at most α/2 and the gains and drops together at most α, per candidate. **There is no error
control across candidates**: with several candidates, one of them is shown better or worse by chance more often than
α. Floors are read intersection-union, each at its nominal level with no correction, since a warning that fires less
often for every floor added is no warning.

**A pass rate the aspect is not decided on is a lead.** Where an aspect declared before its results that other readings
decide it (:func:`~threetears.evals.analysis.bundle.deciding.what_decides`), its pass rate joins neither family and is
called neither better nor worse: it keeps its change and its interval, and can still read within the margin, which is a
claim of its own.

**No worse than the margin is read as a floor is.** A row neither shown better nor shown worse reads ``within_margin``
where the candidate's drop is shown to stay within the aspect's margin: the floor's own reading
(:func:`~threetears.evals.analysis.floors.read_floor`) on the pass rate at the nominal level, uncorrected,
so a row and a ``RateDrop`` floor on the same rate and points never disagree. It needs no correction because of what
it feeds: a candidate is no worse only where it holds on every asked aspect, and a claim made only when every part
holds (an intersection-union test) errs at most α however many parts it has. The cases that would settle an unclear
row are projected at the same level, so a row's count and its floor's are one count.

**The reading is read off the interval.** Each direction is Holm's step-down over its family, carried on the
intervals and made monotone by construction (:func:`_step_down`): a family of ``m`` rows is read on each row's
two-sided bounded interval (:func:`~threetears.evals.analysis.stats.bounded_difference_interval`) at the levels
``1 − α/k``, ``k`` from 1 to ``m``, and a row counts as shown at a level only where it is shown there and at every
looser level, so the procedure never relies on the intervals nesting. A row's interval is read at the level its step
showed it at, or at a level where it does not clear, so its reading and its interval never contradict. One aspect
makes a family of one, read at ``1 − α``, the 95% a floor reads, so a one-aspect campaign's floor on its pass rate and
each candidate's reading against the same margin are one computation and cannot disagree: a drop is shown by
:func:`~threetears.evals.analysis.floors.read_floor` itself, on the pass rate alone, with the floor's case
floor and its bound over lost trials, and a gain by the same rules mirrored. Each row's p is read on its family's
grid, ``α / k`` for the largest ``k`` it reaches (1 where it reaches none), so its Holm-adjusted p
(:func:`~threetears.evals.analysis.stats.holm_adjust`) is at most α exactly where the row is shown, to rounding.

:func:`campaign_readings` reads every aspect's evidence bundle and nothing else: no storage, so a caller resolves the
arms (named and derived, :func:`~threetears.evals.analysis.campaigns.campaign_arms`) and assembles the bundles first.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from statistics import NormalDist, fmean, variance
from types import MappingProxyType
from typing import Final, Literal, Self

from pydantic import Field, ValidationInfo, field_validator, model_validator

from threetears.evals.analysis.bundle.deciding import what_decides
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    TRIAL_PASS_NAME,
    AnalysisContextBundle,
    ArmScoreboard,
)
from threetears.evals.analysis.bundle.trials import holds_a_check, pass_count, reads_a_rate
from threetears.evals.analysis.cells import MEASURE_DEFINITIONS_DIMENSION, split_arms, unread_arms
from threetears.evals.analysis.depth import Depth, Precision, precision
from threetears.evals.analysis.kinds import CampaignKind, campaign_kind
from threetears.evals.analysis.floors import (
    definitions_moved,
    FloorDecision,
    FloorOutcome,
    FloorState,
    FloorStatus,
    FloorReadings,
    RateReading,
    SampleProjection,
    case_cost_usd,
    evaluate_floor,
    floor_readings,
    margin_reading,
    project_rate,
    project_rate_by_repeats,
)
from threetears.evals.analysis.significance import looks_alpha, looks_confidence
from threetears.evals.analysis.said import Said, SaidFigure
from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    SMALL_N_BAND_FLOOR,
    covering_interval,
    holm_adjust,
    interval_clears,
    interval_withheld,
    pooled_rate_interval,
)
from threetears.evals.analysis.style import code, measure_name, unknown_passes_said, unread_trials_said
from threetears.evals.kernel.analysis_measures import BarDecision, BarVerdict
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import CampaignArm
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.kernel.metrics import goal_check_of
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.schema.reading_states import Coordinate

__all__ = [
    "AggregateFigure",
    "AnswerSplit",
    "AggregateWeighting",
    "ArmAggregate",
    "AspectReading",
    "BarState",
    "BarStatus",
    "CampaignAggregate",
    "CampaignKind",
    "CampaignReadings",
    "FloorState",
    "FloorDecision",
    "FloorStatus",
    "MeasureReading",
    "PairReading",
    "ShownReading",
    "campaign_kind",
    "campaign_readings",
    "measure_interval_withheld",
    "PASSED_READING",
    "reading_name",
    "projection_by_repeats",
    "bar_unread",
    "open_on_unread",
    "reading_projection",
    "reading_reason",
]

#: The measure a measurement's readings give an arm's own pass rate, every grader's reading together.
PASSED_READING: Final[str] = "passed"

#: The fields of the readings that hold an arm's label, which :meth:`CampaignReadings.relabelled` prints by a name.
_LABEL_FIELDS = frozenset({"arm_label", "control_label", "first_label", "second_label", "ahead_label"})

#: What one aspect × candidate row shows against the control. ``better``: the gain is shown, its Holm-adjusted p
#: under the campaign's α. ``worse``: a drop past the aspect's margin is shown, likewise. ``within_margin``: neither,
#: and the drop is shown to stay within the margin, at the nominal level as a floor reads (the page says "no worse
#: than the margin"). ``unclear``: none of these. ``within_margin`` is never read on an aspect with no margin, and
#: ``worse`` there only where a question asks the aspect, its drop then tested against zero (a superiority question).
ShownReading = Literal["better", "worse", "within_margin", "unclear"]


#: Where one arm stands against one absolute bar. ``met``: its whole interval is on the good side of the bar, less
#: the measure's margin. ``missed``: on the bad side. ``unclear``: neither, or nothing to read; the reason says which.
BarState = Literal["met", "missed", "unclear"]


class AspectReading(EvalDocumentModel):
    """One candidate on one aspect against the control: the change in pass rate, how sure, and what it shows.

    Every figure is the candidate minus the control, in points of a 0-100 pass rate, so a positive change is a
    candidate passing more.

    **The reading is decided per direction.** The gain and the drop are two Holm families per candidate, so each
    direction has its own p values and its own interval, read at the level that direction's step read it at: ``better`` is the
    gain shown (its interval wholly above zero), ``worse`` the drop past the margin shown (its interval wholly below
    minus the margin, or wholly below zero on an asked aspect with no margin: a superiority question). A row that is
    neither, or a lead (a pass rate its aspect is not decided on, which is called neither), reads ``within_margin`` where its interval at the nominal level, the
    floor's own and uncorrected, lies wholly above minus the margin (``within_interval``): the candidate is shown no
    worse than the control by more than the margin. ``unclear`` is none of these, and a page showing one shows the
    intervals, so a reader sees how far each side is from settling.
    """

    aspect: str = Field(description="The aspect's label.")
    arm: str = Field(description="The candidate's variant key.")
    arm_label: str = Field(description="What a reader calls the candidate: its arm's label, else its variant's name.")
    change: float = Field(
        description=(
            "The candidate's pass rate minus the control's, in points (positive = better): the mean of the per-case "
            "shares its intervals read, so it always lies in them; on the trial counts only where no interval was read."
        )
    )
    rig: str | None = Field(
        default=None,
        description=(
            "The test setup (apparatus class) whose per-case shares `change` and the intervals read, where both arms "
            "ran under more than one; None where they share one, or none. The counts are over every rig."
        ),
    )
    gain_interval: tuple[float, float] | None = Field(
        description=(
            "The change's interval in points, low then high, at `gain_confidence`: what `better` is read on. None "
            "when the arms' cases cannot bound it."
        )
    )
    gain_confidence: float | None = Field(
        description=(
            "The level `gain_interval` is read at: the level the gains' step-down showed the row at, or, not shown, "
            "a level at which its interval does not clear, so the interval and the gain reading never contradict. "
            "None with no interval."
        )
    )
    drop_interval: tuple[float, float] | None = Field(
        description=(
            "The change's interval in points, low then high, at `drop_confidence`: what `worse` is read on, against "
            "the margin, or against zero on an asked aspect with no margin. None when the arms' cases cannot bound "
            "it, or the aspect declares no margin and is asked no question."
        )
    )
    drop_confidence: float | None = Field(
        description=(
            "The level `drop_interval` is read at, by the rule `gain_confidence` is, in the drops' family. None with "
            "no interval."
        )
    )
    gain_p: float | None = Field(
        description=(
            "The gain's p, unadjusted, on its family's grid: `α / k` for the largest `k` at which the gain is shown at "
            "`1 − α/k` and every looser level (its interval above zero, at the case floor, past the lost trials), 1 "
            "where it is shown at none. None when untested, which a pass rate its aspect is not decided on always is."
        )
    )
    gain_p_holm: float | None = Field(
        description=(
            "`gain_p` Holm-adjusted across this candidate's aspects: at most α exactly where the row reads `better` "
            "(to rounding). None when untested."
        )
    )
    within_interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The change's interval in points, low then high, at the nominal level (`stats.INTERVAL_LEVEL`) with no "
            "correction, as a floor reads it (under a plan of L looks, at 1 − (1 − level)/L, as a floor's held is "
            "read): what `within_margin` is read on, and what an unclear row's `projection` counts from. None when "
            "the arms' cases cannot bound it, or the aspect declares no margin."
        ),
    )
    drop_p: float | None = Field(
        description=(
            "The drop's p past the margin (past zero on an asked aspect with no margin), unadjusted, on its family's "
            "grid as `gain_p` is. None when untested, which an aspect with no margin asked no question always is."
        )
    )
    drop_p_holm: float | None = Field(
        description=(
            "`drop_p` Holm-adjusted across this candidate's aspects: at most α exactly where the row reads `worse`. "
            "None when untested."
        )
    )
    reading: ShownReading = Field(
        description="What the row shows: `better`, `worse`, `within_margin` (no worse than the margin) or `unclear`."
    )
    margin: float | None = Field(
        description=(
            "The aspect's margin in points, the drop tested against. None = none declared: the row is never "
            "`within_margin`, and `worse` only where a question asks the aspect, its drop tested against zero."
        )
    )
    control_cases: int = Field(ge=0, description="The usable cases the control's rate was read over.")
    arm_cases: int = Field(ge=0, description="The usable cases the candidate's rate was read over.")
    control_passed: int = Field(ge=0, description="Trials the control passed.")
    control_trials: int = Field(ge=0, description="Trials the control was measured on.")
    arm_passed: int = Field(ge=0, description="Trials the candidate passed.")
    arm_trials: int = Field(ge=0, description="Trials the candidate was measured on.")
    projection: SampleProjection | None = Field(
        description=(
            "For an `unclear` row, the drop side only: the cases at which four reruns in five would show the "
            "candidate no worse than the control by more than the aspect's margin (read `within_margin`), at "
            "`within_interval`'s level, as a floor's are. None for a settled row, for an aspect with no margin, or "
            "where nothing can be projected. No gain is projected. A row frozen by a build that sized a coin toss "
            "keeps that count: `reading_projection` reads today's."
        )
    )
    reason: str = Field(
        default="",
        description=(
            "Why the row reads as it does, in one plain sentence naming the arms: what its interval showed, or what "
            "kept it unclear (too few cases, lost trials, an interval reaching both sides)."
        ),
    )
    confirmatory: bool = Field(
        default=False,
        description=(
            "Whether the reading confirms anything: the campaign asks this aspect a question (the bundle's "
            "`question_declared`), whenever it was asked. False reads it as a lead, which the page says."
        ),
    )
    control_depth: Depth | None = Field(
        default=None,
        description="How deep the control was measured on the aspect, over every rig (`ArmScoreboard.depth`).",
    )
    arm_depth: Depth | None = Field(
        default=None, description="How deep the candidate was measured on the aspect, over every rig."
    )
    depth_differs: int | None = Field(
        default=None,
        description=(
            "Of the paired cases the intervals read, those the two arms ran a different number of times. None where "
            "the cases are unpaired or no trials per case were carried."
        ),
    )
    paired_cases: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "The cases both arms ran under one test setup, which `change` and the intervals read case by case. Left "
            "out where that is every usable case of the arm with fewer (and on a reading frozen before the field); 0 "
            "where the two share too few cases to pair, and each arm is read on its own."
        ),
    )
    precision: Precision | None = Field(
        default=None,
        description=(
            "What limits the change's interval at the nominal level: each arm's own half-width, the arm limiting it, "
            "and the between-case share of its variance that extra repeats cannot lower. None with no interval."
        ),
    )

    @field_validator("precision")
    @classmethod
    def _control_side_first(cls, precision: Precision | None, info: ValidationInfo) -> Precision | None:
        """Each arm's own half-width in the order the comparison read its sides: the control's, then the candidate's.

        The order is held only by the mapping's keys, and a store keeps no mapping's key order (a ``jsonb`` column
        holds its keys shortest first), so it is put back on every read, where the planner's message and the page read
        the sides in it.
        """
        arm = info.data.get("arm")
        if precision is None or arm not in precision.half_widths:
            return precision
        return _in_side_order(precision, sorted(precision.half_widths, key=lambda key: key == arm))


class PairReading(EvalDocumentModel):
    """Two arms of a choice on one aspect: the difference between them, how sure, and which is shown ahead.

    A pair is direction-free: ``first`` and ``second`` are in the campaign's arm order, and nothing about which is
    first is a claim. Every figure is ``first`` minus ``second`` in points of a 0-100 pass rate.
    """

    aspect: str = Field(description="The aspect's label.")
    first: str = Field(description="The first arm's variant key, in the campaign's arm order.")
    first_label: str = Field(description="What a reader calls the first arm.")
    second: str = Field(description="The second arm's variant key.")
    second_label: str = Field(description="What a reader calls the second arm.")
    change: float = Field(
        description=(
            "The first arm's pass rate minus the second's, in points: the mean of the per-case shares `interval` "
            "reads, so it always lies in it; on the trial counts only where no interval was read."
        )
    )
    rig: str | None = Field(
        default=None,
        description=(
            "The test setup whose per-case shares `change` and `interval` read, where both arms ran under more than "
            "one; None where they share one, or none. The counts are over every rig."
        ),
    )
    interval: tuple[float, float] | None = Field(
        description="The difference's two-sided bounded interval in points at `confidence`; None when unbounded."
    )
    confidence: float | None = Field(
        description="The level `interval` is read at, by the step-down over every pair × aspect. None with none."
    )
    p: float | None = Field(description="The pair's p on its family's grid, unadjusted. None when untested.")
    p_holm: float | None = Field(
        description="`p` Holm-adjusted across every pair × aspect: at most α exactly where an arm is ahead."
    )
    ahead: str | None = Field(
        description=(
            "The variant key of the arm shown ahead (`first` or `second`): the interval excludes zero, every arm at "
            "the case floor, and past the lost trials. None = no separation. A reading, never a pick."
        )
    )
    ahead_label: str | None = Field(
        default=None, description="What a reader calls the arm shown ahead; None with no separation."
    )
    reason: str = Field(default="", description="Why, in one plain sentence naming the arms.")
    confirmatory: bool = Field(
        default=False, description="Whether the campaign asks this aspect a question, whenever it was asked."
    )
    first_cases: int = Field(ge=0, description="The first arm's usable cases.")
    second_cases: int = Field(ge=0, description="The second arm's usable cases.")
    first_passed: int = Field(ge=0, description="Trials the first arm passed.")
    first_trials: int = Field(ge=0, description="Trials the first arm was measured on.")
    second_passed: int = Field(ge=0, description="Trials the second arm passed.")
    second_trials: int = Field(ge=0, description="Trials the second arm was measured on.")
    first_depth: Depth | None = Field(
        default=None, description="How deep the first arm was measured on the aspect, over every rig."
    )
    second_depth: Depth | None = Field(
        default=None, description="How deep the second arm was measured on the aspect, over every rig."
    )
    depth_differs: int | None = Field(
        default=None,
        description=(
            "Of the paired cases the interval reads, those the two arms ran a different number of times. None where "
            "the cases are unpaired or no trials per case were carried."
        ),
    )
    paired_cases: int | None = Field(
        default=None,
        ge=0,
        exclude_if=lambda value: value is None,
        description=(
            "The cases both arms ran under one test setup, which `change` and `interval` read case by case. Left "
            "out where that is every usable case of the arm with fewer (and on a reading frozen before the field); 0 "
            "where the two share too few cases to pair, and each arm is read on its own."
        ),
    )
    precision: Precision | None = Field(
        default=None,
        description=(
            "What limits the interval at the nominal level: each arm's own half-width (by variant key), the arm "
            "limiting it, and the between-case share of its variance. None with no interval."
        ),
    )

    @field_validator("precision")
    @classmethod
    def _sides_in_key_order(cls, precision: Precision | None) -> Precision | None:
        """Each arm's own half-width in the order the pair's comparison read its sides: by variant key.

        Put back on every read, as a candidate's reading puts its sides back: a store keeps no mapping's key order.
        """
        return None if precision is None else _in_side_order(precision, sorted(precision.half_widths))


def _in_side_order(precision: Precision, sides: Sequence[str]) -> Precision:
    """``precision`` with each side's own half-width in ``sides``' order; the same object when it already is."""
    if list(precision.half_widths) == list(sides):
        return precision
    return precision.model_copy(update={"half_widths": {side: precision.half_widths[side] for side in sides}})


class AnswerSplit(EvalDocumentModel):
    """One arm that is not read as an arm on one aspect, because of one coordinate of its identity.

    ``coordinate`` says which. ``served_model``: the arm's results there were answered by more than one candidate
    model, or by one no response named in more than one run, so its cells hold one answering model each
    (``Cell.rig_class_id``) and each is compared with the control in the aspect's bundle. ``measure_definition``:
    its runs there were read under more than one definition of a host measure, or under none recorded (``cells`` of
    two or more), or under another than the control's, or none recorded, so the two share no test setup (``cells`` of
    one). Nothing is read for the ARM on that aspect: no row, no floor and no pair names it, since a change or a
    verdict for the arm would be one cell's presented as the arm's, beside counts that pool them. A control so held
    withholds every candidate's row on the aspect.
    """

    aspect: str = Field(min_length=1, description="The aspect's label.")
    arm: str = Field(min_length=1, description="The arm's variant key.")
    arm_label: str = Field(description="What a reader calls the arm.")
    cells: int = Field(
        ge=1,
        description=(
            "How many cells the arm holds there on the coordinate: two or more where the arm is split, one where "
            "its one cell shares no test setup with the control's (measure_definition only)."
        ),
    )
    served_models: list[str] = Field(
        default_factory=list, description="The models the provider's responses named for the arm there, sorted."
    )
    unrecorded: bool = Field(
        default=False,
        description=(
            "Whether the coordinate went unrecorded on some of the arm's runs there: responses that named no model, "
            "or host measures read under no recorded definition. Each such run is a cell of its own."
        ),
    )
    # Left out of the document where it is the served model, so a split stored before the field reads as it was.
    coordinate: Coordinate = Field(
        default="served_model",
        exclude_if=lambda value: value == "served_model",
        description="The coordinate of its identity the arm is not read as one arm on.",
    )


class BarStatus(EvalDocumentModel):
    """One arm against one absolute bar on one aspect: met, missed or unclear, as the bundle adjudicated it."""

    aspect: str = Field(description="The aspect's label.")
    arm: str = Field(description="The arm's variant key.")
    arm_label: str = Field(description="What a reader calls the arm.")
    measure: str = Field(description="What the bar is read on, as the bar names it.")
    bar: float = Field(description="The bar's threshold, in the measure's own units.")
    direction: Literal["higher_is_better", "lower_is_better"] = Field(description="Which way clearing it runs.")
    status: BarState = Field(description="`met`, `missed` or `unclear`.")
    value: float | None = Field(description="The arm's value on the measure; None with no observation.")
    interval: tuple[float, float] | None = Field(
        description="The interval the status was read on, in the measure's units; None below two observations."
    )
    margin: float | None = Field(description="The measure's declared margin the bar was read with; None with none.")
    decision: BarDecision = Field(
        description=(
            "The bundle's decision the status was read from (`BarVerdict.decision`): what the reason a page words for "
            "it says (:meth:`reason`)."
        )
    )

    def reason(self, measure: str, *, unread: tuple[int, int, int] = (0, 0, 0)) -> str:
        """Why, in one plain sentence naming the arm and the measure, the measure called ``measure``: worded when a
        page is rendered, since the readings hold the measure by its key and no name is evidence (owner ruling,
        2026-11-11). A page names it as its aspect's catalog does (:func:`reading_name`), or a goal check by its
        declared display name.

        :param measure: What the page calls the bar's measure.
        :param unread: The arm's trials that were not read on it (:func:`bar_unread`): those the interval counts at
            both ends, those left out since the measure declares no range, and how many of the last the arm failed where
            they keep the bar from being met.
        :return: The sentence.
        """
        why = _BAR_STATES[self.decision][1]
        if self.decision == "undecided" and self.interval is not None:
            higher = self.direction == "higher_is_better"
            if interval_clears(self.interval, self.bar, margin=self.margin, higher_is_better=higher):
                why = _HELD_OPEN_BY_FAILURES
        if said := unread_trials_said(*unread):
            why = f"{why} ({said})"
        return _bar_reason(self.arm_label, self.status, measure, why)


class MeasureReading(EvalDocumentModel):
    """One arm's value on one measure on one aspect, with its interval: what a measurement reports."""

    aspect: str = Field(description="The aspect's label.")
    arm: str = Field(description="The arm's variant key.")
    arm_label: str = Field(description="What a reader calls the arm.")
    measure: str = Field(
        description=(
            "The measure's key; `passed` for the trials' own pass rate. A page names it when it is rendered "
            "(:func:`reading_name`): the readings hold no name."
        )
    )
    rig: str | None = Field(
        default=None,
        description=(
            "The test setup the value was measured under: a measure is read per cell, an arm under each rig apart. "
            "None for the trials' pass rate, which is counted over every rig."
        ),
    )
    value: float | None = Field(description="The arm's value: a mean, or a share for a rate. None with none.")
    interval: tuple[float, float] | None = Field(
        description=(
            "The value's interval: the cell summary's own, or for the pass rate the Wilson interval on its count with "
            "the cases as the independent draws (`stats.pooled_rate_interval`). None below two cases, and where the "
            "cell's summary has a standard error and withholds its interval (a spend or a time with under five cases "
            "above zero, a measure that read zero on every case): `measure_interval_withheld` gives the reason."
        )
    )
    passed: int | None = Field(default=None, description="For the pass rate, the trials passed; None otherwise.")
    trials: int | None = Field(default=None, description="For the pass rate, the usable trials; None otherwise.")
    cases: int = Field(ge=0, description="The independent cases behind the value.")
    higher_is_better: bool | None = Field(default=None, description="Which way is better; None where undeclared.")


# =============================================================================
# Across aspects: each arm's figures, every aspect weighed alike
# =============================================================================


class AggregateFigure(EvalDocumentModel):
    """One arm's figure across every aspect, each aspect weighed alike, with its interval; or withheld, naming the
    aspects that lack it, since a mean over the aspects that have it would weigh the rest at nought."""

    value: float | None = Field(
        description="The equal-weight mean of the aspects' figures, in the figure's unit; None where withheld."
    )
    interval: tuple[float, float] | None = Field(
        description=(
            "The mean's interval at the aggregate's `level`, low then high, each aspect's standard error taken as "
            "independent of the others' (`AggregateWeighting.intervals`), clipped to the values the figure can take; "
            "None where withheld."
        )
    )
    missing: list[str] = Field(
        default_factory=list,
        description="The labels of the aspects lacking the figure or its standard error, in the campaign's order.",
    )

    @model_validator(mode="after")
    def _withheld_names_why(self) -> Self:
        """Refuse a figure that is withheld without naming an aspect, or given beside a missing one.

        :raises ValueError: ``value`` and ``interval`` are not both set or both None, or ``missing`` is empty exactly
            when they are None.
        """
        if (self.value is None) != (self.interval is None):
            raise ValueError("an aggregate figure carries its value and its interval together, or neither")
        if (self.value is None) != bool(self.missing):
            raise ValueError("an aggregate figure is withheld exactly when it names the aspects lacking it")
        return self


class AggregateWeighting(EvalDocumentModel):
    """How a campaign's figures across aspects weigh each aspect, and what their intervals assume."""

    basis: Literal["equal"] = Field(
        default="equal", description="`equal`: every aspect weighs the same, whatever its cases or its trials."
    )
    weights: dict[str, float] = Field(description="Each aspect's weight, by its label; they sum to 1.")
    intervals: Literal["aspects_independent"] = Field(
        default="aspects_independent",
        description=(
            "`aspects_independent`: a mean's standard error is the root of the weighted sum of the aspects' squared "
            "standard errors, as though no two aspects' figures moved together."
        ),
    )

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> Self:
        """Refuse weights that do not sum to one, or a negative weight.

        :raises ValueError: A weight is negative, or the weights sum to other than 1.
        """
        if any(weight < 0 for weight in self.weights.values()) or not math.isclose(
            math.fsum(self.weights.values()), 1.0
        ):
            raise ValueError(f"an aggregate's weights are each at least nought and sum to 1; got {self.weights}")
        return self


class ArmAggregate(EvalDocumentModel):
    """One arm's figures across every aspect: what it passes and what a reply costs it, and, for a change's candidate,
    its change against the control. Descriptive: no figure here is tested, and none decides a reading, a floor or a
    bar."""

    arm: str = Field(description="The arm's variant key.")
    arm_label: str = Field(description="What a reader calls the arm.")
    pass_rate: AggregateFigure = Field(
        description=(
            "Its pass rate in percent: each aspect's usable trials passed, its standard error read off the Wilson "
            "interval with the cases as the draws (`stats.pooled_rate_interval`)."
        )
    )
    change: AggregateFigure | None = Field(
        default=None,
        description=(
            "A change's candidate: its change against the control in points, each aspect's the row's own "
            "(`AspectReading.change`), its standard error over the per-case shares the row reads. None for the "
            "control and in a choice."
        ),
    )
    cost: AggregateFigure = Field(
        description=(
            "What a reply costs it in US dollars: each aspect's scoreboard cost per reply, its standard error the "
            "arm's one cell's on the cost per reply (an arm under several test setups on an aspect has none there)."
        )
    )
    cheaper_on: list[str] | None = Field(
        default=None,
        description=(
            "A change's candidate: the aspects where its cost per reply is below the control's, by the two points; "
            "None for the control and in a choice."
        ),
    )
    dearer_on: list[str] | None = Field(
        default=None,
        description=(
            "A change's candidate: the aspects where its cost per reply is above the control's, by the two points; "
            "None for the control and in a choice."
        ),
    )


class CampaignAggregate(EvalDocumentModel):
    """Every arm's figures across a campaign's aspects, with the weighting they are read under."""

    weighting: AggregateWeighting = Field(description="How each aspect is weighed, and what the intervals assume.")
    level: float = Field(gt=0.0, lt=1.0, description="The two-sided level every interval here is read at.")
    arms: list[ArmAggregate] = Field(
        description=(
            "One entry per arm a scorecard column holds: a change's control, then each candidate with a row; a "
            "choice's arms in the order its pairs name them."
        )
    )

    def arm(self, variant_key: str) -> ArmAggregate | None:
        """One arm's figures, by its variant key; None for an arm the aggregate does not hold.

        :param variant_key: The arm's variant key.
        :return: Its figures, or None.
        """
        return next((arm for arm in self.arms if arm.arm == variant_key), None)


class CampaignReadings(EvalDocumentModel):
    """Everything code reads off a campaign, by its kind: for a change, one row per aspect × candidate and one status
    per floor × candidate; for a choice, one reading per pair of arms per aspect; for a measurement, each arm's
    measures; for every kind, each arm against each absolute bar.

    Each candidate's rows are corrected across its own aspects (Holm, gains and drops apart, each direction erring at
    most α/2); nothing corrects across candidates, so with several, one is shown by chance more often than α. A row
    no worse than the margin is read at the nominal level with no correction, as a floor is.
    """

    campaign_id: str = Field(description="The campaign read.")
    alpha: float = Field(
        gt=0.0,
        lt=1.0,
        description=(
            "The campaign's α: the error each candidate's two Holm families are read for, held over every look a plan "
            "allows whose size was fixed before its data, and over planner-sized extends only where "
            "`significance.plan_kept` shows it (on the bounded test, not on the t test); under a plan each look is "
            "tested at `look_alpha`."
        ),
    )
    # Left out with no plan, so readings with none dump as they did.
    look_alpha: float | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The level each look's two Holm families are tested at under a plan of L looks (the largest plan among the "
            "aspects): alpha / L. None with no plan in force, where each look is tested at `alpha`."
        ),
    )
    # Left out with no plan, so readings with none dump as they did.
    planned_looks: int | None = Field(
        default=None, ge=2, exclude_if=lambda value: value is None, description="The L of `look_alpha`; None with none."
    )
    control: str | None = Field(description="The control arm's variant key; None when the campaign declares none.")
    control_label: str = Field(description="What a reader calls the control; empty when there is none.")
    aspects: list[str] = Field(description="The aspects' labels, in the campaign's order.")
    readings: list[AspectReading] = Field(description="One row per aspect × candidate, aspect by aspect.")
    floors: list[FloorStatus] = Field(description="One status per floor × candidate, in the floors' order.")
    kind: CampaignKind = Field(
        default="change",
        description="What the campaign is, from its arms (`campaign_kind`): which of the lists below code fills.",
    )
    pairs: list[PairReading] = Field(
        default_factory=list, description="A choice's pairs, aspect by aspect, each pair once. Empty otherwise."
    )
    bars: list[BarStatus] = Field(
        default_factory=list, description="Every arm against every absolute bar, aspect by aspect, for every kind."
    )
    measures: list[MeasureReading] = Field(
        default_factory=list, description="A measurement's measures, aspect by aspect. Empty otherwise."
    )
    aggregate: CampaignAggregate | None = Field(
        default=None,
        description=(
            "A change's or a choice's figures across every aspect, each aspect weighed alike. "
            "None for a measurement, and on readings frozen before the aggregate was read."
        ),
    )
    # Left out of the document when empty, so readings over arms each answered by one model are stored as before.
    answer_splits: list[AnswerSplit] = Field(
        default_factory=list,
        exclude_if=lambda splits: not splits,
        description=(
            "Each arm whose results on an aspect were answered by more than one candidate model, aspect by aspect: "
            "it has no row, floor status or pair there (a split control leaves the aspect none), and is read per "
            "model in the aspect's bundle."
        ),
    )

    @field_validator("aspects")
    @classmethod
    def _each_aspect_once(cls, labels: list[str]) -> list[str]:
        """Refuse an aspect named twice: a label is what every row and every floor says it was read on.

        :param labels: The aspects' labels.
        :return: The labels.
        :raises ValueError: A label appears twice.
        """
        if duplicates := sorted({label for label in labels if labels.count(label) > 1}):
            raise ValueError(f"aspects names {', '.join(duplicates)} more than once; an aspect's label is unique")
        return labels

    def missed_bars(self) -> list[BarStatus]:
        """Every bar an arm misses, in order: what the page opens with, as it does a broken floor.

        :return: The missed statuses.
        """
        return [status for status in self.bars if status.status == "missed"]

    def broken_floors(self) -> list[FloorStatus]:
        """Every floor a candidate breaks, in order: what the page opens with.

        :return: The broken statuses.
        """
        return [status for status in self.floors if status.status == "broken"]

    def arm_labels(self) -> dict[str, str]:
        """What a reader calls each arm the readings name, by variant key, for every kind: the control, every candidate
        with a row, both arms of every pair, every arm measured or held to a bar. What an aspect's own page is built
        with (``build_code_only_report(..., arm_labels=...)``), so a fold names the arms as the campaign's table does.

        :return: Variant key → label.
        """
        labels = {self.control: self.control_label} if self.control is not None else {}
        labels.update({row.arm: row.arm_label for row in self.readings})
        for pair in self.pairs:
            labels.update({pair.first: pair.first_label, pair.second: pair.second_label})
        labels.update({measure.arm: measure.arm_label for measure in self.measures})
        labels.update({status.arm: status.arm_label for status in self.bars})
        labels.update({split.arm: split.arm_label for split in self.answer_splits})
        return labels

    def relabelled(self, names: Mapping[str, str]) -> CampaignReadings:
        """The readings as a page prints them, each arm ``names`` names by that name: in every label field and in every
        reason sentence that names it, the label as read replaced, bounded, by the name. For print only: what was read,
        and the readings a bundle freezes and fingerprints, keep the labels they were read under.

        :param names: The name each arm is printed by, by variant key (:func:`~threetears.evals.analysis.report.words.
            printed_arm_labels`); an arm it does not name keeps its label.
        :return: The readings, relabelled; these very readings where no name differs from its label.
        """
        held = self.arm_labels()
        moved = {held[key]: name for key, name in names.items() if key in held and held[key] and held[key] != name}
        if not moved:
            return self
        found = re.compile("|".join(rf"(?<!\w){re.escape(old)}(?!\w)" for old in sorted(moved, key=len, reverse=True)))

        def walked(node: object) -> object:
            if isinstance(node, dict):
                return {
                    key: moved.get(value, value)
                    if key in _LABEL_FIELDS and isinstance(value, str)
                    else found.sub(lambda match: moved[match.group(0)], value)
                    if key == "reason" and isinstance(value, str)
                    else walked(value)
                    for key, value in node.items()
                }
            if isinstance(node, list):
                return [walked(item) for item in node]
            return node

        return CampaignReadings.model_validate(walked(self.model_dump(mode="json")))

    def on_aspect(self, aspect: str) -> list[AspectReading]:
        """The rows read on one aspect, in candidate order.

        :param aspect: The aspect's label.
        :return: Its rows; empty for a label the campaign does not hold.
        """
        return [reading for reading in self.readings if reading.aspect == aspect]


# =============================================================================
# Reading a campaign
# =============================================================================

#: The fewest usable cases on every arm before a row can be shown either way: the floors' case floor.
_CASE_FLOOR = SMALL_N_BAND_FLOOR


class _Floors:
    """One read's floor readings, each arm pair on each bundle read once at the nominal level.

    A campaign's readings read one pair's floor readings for its row, its pass rate
    (:func:`~threetears.evals.analysis.floors.aspect_pass_rate`, the overall rate among them) and its change
    across aspects; each reading bisects bounded intervals afresh, so each pair is read here once and every one of
    those takes it from here. Keyed by the bundle's identity, which the memo holds, so a key is never reused.
    """

    def __init__(self) -> None:
        # One entry per (bundle, arm pair) a campaign reads: tens, so a frozen map rebuilt whole on a new one.
        self._read: Mapping[tuple[int, str, str], tuple[AnalysisContextBundle, FloorReadings]] = MappingProxyType({})

    def readings(self, bundle: AnalysisContextBundle, control: str, candidate: str) -> FloorReadings:
        """:func:`~threetears.evals.analysis.floors.floor_readings` at its defaults, read once."""
        key = (id(bundle), control, candidate)
        if key not in self._read:
            self._read = MappingProxyType({**self._read, key: (bundle, floor_readings(bundle, control, candidate))})
        return self._read[key][1]

    def pass_rate(self, bundle: AnalysisContextBundle, control: str, candidate: str) -> RateReading | None:
        """:func:`~threetears.evals.analysis.floors.aspect_pass_rate` at its defaults: :meth:`readings`'
        overall rate (:meth:`~threetears.evals.analysis.floors.FloorReadings.pass_rate`)."""
        return self.readings(bundle, control, candidate).pass_rate()


@dataclass
class _Row:
    """One aspect × candidate row while it is read: its evidence, whether its pass rate is one of the readings its aspect
    is decided on, and its pass rate at each level it was read at."""

    aspect: str
    margin: float | None
    control_key: str
    control_label: str
    arm_key: str
    arm_label: str
    base: FloorReadings
    rate: RateReading
    confirmatory: bool
    rigs: list[str]
    levels: dict[float, RateReading]
    drops: dict[float, tuple[FloorOutcome, Said]]
    depths: Mapping[str, Depth | None]
    decides: bool = True

    def at(self, confidence: float) -> RateReading:
        """The pass rate with its bounded interval at ``confidence``, computed again from the same per-case values a
        floor reads, by the same function, once per level; the nominal level's is the floor's own reading."""
        if confidence == self.rate.confidence or self.rate.samples is None:
            return self.rate
        if confidence not in self.levels:
            interval = self.rate.interval_at(confidence)
            self.levels[confidence] = replace(self.rate, interval=interval, confidence=confidence)
        return self.levels[confidence]

    def within(self, confidence: float) -> RateReading:
        """The pass rate as a claim of within the margin reads it: its interval at ``confidence``, the level that claim
        is read at (under a plan of looks, already the tighter one, so it is not tightened again)."""
        return replace(self.at(confidence), looks=None) if self.rate.looks else self.at(confidence)

    def fewest(self) -> int | None:
        """The fewer usable cases of the two arms; None when either was not counted."""
        return self.base.fewest_cases()

    def gain_shown(self, confidence: float) -> bool:
        """Whether the gain is shown at ``confidence``: every arm at the case floor, the interval wholly above zero,
        and still a gain with every lost trial given its worst outcome for the candidate (the floor's rules, mirrored)."""
        rate = self.at(confidence)
        fewest = self.fewest()
        if rate.interval is None or fewest is None or fewest < _CASE_FLOOR:
            return False
        return rate.interval[0] > 0 and rate.drop_bounds()[1] < 0

    @property
    def against_zero(self) -> bool:
        """Whether the drop is tested against zero: a question asks the aspect and declares no margin, so it asks
        whether the candidate does better (a superiority question), and a drop shown is shown worse."""
        return self.margin is None and self.confirmatory

    def drop_tested(self) -> bool:
        """Whether the row's drop is tested at all: against the margin, or against zero under a superiority
        question; an aspect asked nothing with no margin tests none."""
        return self.rate.interval is not None and (self.margin is not None or self.against_zero)

    def drop_shown(self, confidence: float) -> bool:
        """Whether the drop is shown at ``confidence``: past the margin by the floor's own reading
        (:meth:`drop_verdict`); with no margin under a question, by the rules a gain is read by, mirrored: every arm
        at the case floor, the interval wholly below zero, and still a drop with every lost trial given its best
        outcome for the candidate."""
        if self.margin is not None:
            return self.drop_verdict(confidence)[0] == "broken"
        rate = self.at(confidence)
        fewest = self.fewest()
        if not self.against_zero or rate.interval is None or fewest is None or fewest < _CASE_FLOOR:
            return False
        return rate.interval[1] < 0 and rate.drop_bounds()[0] > 0

    def drop_verdict(self, confidence: float) -> tuple[FloorOutcome, Said]:
        """The drop against the margin at ``confidence``, and the reason: the floor's own reading on the pass rate
        alone, at that level (:func:`~threetears.evals.analysis.floors.margin_reading`, which a tie on the pass rate
        reads too).
        ``broken`` is the drop shown past the margin, ``held`` the drop shown within it, ``unclear`` neither; with no
        margin, ``unclear`` with no reason. The reason's figures are held as numbers
        (:class:`~threetears.evals.analysis.said.Said`)."""
        if self.margin is None:
            return "unclear", Said()
        if confidence not in self.drops:
            verdict = margin_reading(
                self.base,
                self.at(confidence),
                aspect=self.aspect,
                margin=self.margin,
                control=self.control_label,
                candidate=self.arm_label,
                confidence=confidence,
            )
            self.drops[confidence] = (verdict.outcome, verdict.reason)
        return self.drops[confidence]


def _high(rate: RateReading) -> float:
    """The interval's high end as a share, or infinity with none."""
    return rate.interval[1] if rate.interval is not None else math.inf


@dataclass(frozen=True)
class _Decision:
    """One row in one direction's family: whether it is shown, the level its interval is read at, and its p."""

    shown: bool
    level: float
    p: float


def _step_down(rows: Sequence[int], shown: Callable[[int, float], bool], alpha: float) -> dict[int, _Decision]:
    """Holm's step-down on one family, read on the intervals and made monotone by construction.

    The family of ``m`` rows is read at the levels ``1 − α/k``, ``k`` from 1 to ``m``, loosest first. A row's
    **reach** is the largest ``k`` at which it is shown at that level and at every looser one, so whether a row
    counts as shown never rises as the level tightens, whatever the interval does between levels. With ``k`` rows
    not yet shown, a step shows every one whose reach is at least ``k``; they leave, and the next step reads the rest
    at their new ``k``; a step showing none ends it. This is Holm's procedure exactly on the p values ``α / reach``
    (1 where the reach is 0): a row is shown exactly where its Holm-adjusted p is at most ``α``. Each such p is valid
    (a row reaches ``k`` only where its interval at ``1 − α/k`` clears), so the family's error is Holm's.

    A shown row's interval is read at the level its step showed it at; one not shown at the last step's level, or,
    where its interval clears there but not at some looser level, at the loosest level it does not clear, so its
    interval never says it was shown.

    :return: Each row's decision.
    """
    size = len(rows)
    grid = [1.0 - alpha / k for k in range(1, size + 1)]
    reach: dict[int, int] = {}
    for index in rows:
        reached = 0
        for k, level in enumerate(grid, start=1):
            if not shown(index, level):
                break
            reached = k
        reach[index] = reached
    decided: dict[int, _Decision] = {}
    remaining = list(rows)
    while remaining:
        k = len(remaining)
        hits = [index for index in remaining if reach[index] >= k]
        if not hits:
            for index in remaining:
                level = grid[k - 1] if not shown(index, grid[k - 1]) else grid[reach[index]]
                decided[index] = _Decision(shown=False, level=level, p=_p(alpha, reach[index]))
            break
        for index in hits:
            decided[index] = _Decision(shown=True, level=grid[k - 1], p=_p(alpha, reach[index]))
        remaining = [index for index in remaining if index not in hits]
    return decided


def _p(alpha: float, reach: int) -> float:
    """A row's p on its family's grid: ``α / reach``, 1 for a row shown at no level."""
    return alpha / reach if reach else 1.0


def _families(rows: Sequence[_Row], keep: Callable[[_Row], bool]) -> list[list[int]]:
    """One family per candidate, in candidate order: the rows of that candidate ``keep`` admits, across its aspects."""
    by_arm: dict[str, list[int]] = {}
    for index, row in enumerate(rows):
        if keep(row):
            by_arm.setdefault(row.arm_key, []).append(index)
    return list(by_arm.values())


def _decided(
    rows: Sequence[_Row], keep: Callable[[_Row], bool], shown: Callable[[int, float], bool], alpha: float
) -> dict[int, _Decision]:
    """Every family's step-down, each candidate's apart."""
    decided: dict[int, _Decision] = {}
    for family in _families(rows, keep):
        decided.update(_step_down(family, shown, alpha))
    return decided


def _is_a_lead(bundle: AnalysisContextBundle, arm: str) -> bool:
    """Whether an arm's pass rate is one of the aspect's leads against the control: the comparison on it, or on the one
    check that is it case for case, decides nothing."""
    leads = bundle.multiple_comparisons.exploratory
    return leads is not None and any(
        (comparison.reading == "trial" or comparison.whole_pass) and comparison.contrast.variant_key == arm
        for comparison in leads.comparisons
    )


def _choice_is_a_lead(bundle: AnalysisContextBundle) -> bool:
    """Whether the pass rate a choice's pairs are compared on is no reading the aspect is decided on: with no control the
    bundle holds no family, so it is read off the declaration the family would be built from. A primary reading naming
    the one check the design makes a pass of names the pass rate."""
    deciding = what_decides(bundle.declared, rated=holds_a_check(bundle), first_result_at=bundle.first_result_at)
    if deciding.holds(("trial", TRIAL_PASS_NAME), bundle.measure_catalog):
        return False
    checks = bundle.declared.design.pass_checks if bundle.declared is not None else []
    return len(checks) != 1 or checks[0] not in deciding.primaries


def _bundle_control(bundle: AnalysisContextBundle) -> str | None:
    """The control's variant key in one aspect's evidence, when it ran there."""
    arm = bundle.design.control_arm
    key = arm.variant_key if arm is not None else None
    return key if any(board.variant_key == key for board in bundle.scoreboard) else None


def _checked_bundles(
    campaign: EvalCampaign, bundles: Mapping[str, AnalysisContextBundle]
) -> dict[str, AnalysisContextBundle]:
    """Every aspect's bundle, refused unless there is exactly one per aspect and each reads the aspect it is keyed by."""
    labels = [aspect.label for aspect in campaign.aspects]
    if missing := [label for label in labels if label not in bundles]:
        raise RefusedInput(
            f"campaign {campaign.id} has no evidence bundle for aspect(s) {', '.join(missing)}",
            remedy="pass one bundle per aspect, each assembled for that aspect and keyed by its label",
        )
    if stray := sorted(set(bundles) - set(labels)):
        raise RefusedInput(
            f"campaign {campaign.id} holds no aspect labelled {', '.join(stray)}",
            remedy="key each bundle by the label of the aspect it was assembled for",
        )
    if wrong := [label for label in labels if bundles[label].aspect != label]:
        raise RefusedInput(
            "the bundle keyed by " + ", ".join(f"{label} reads aspect {bundles[label].aspect}" for label in wrong),
            remedy="key each bundle by the label of the aspect it was assembled for",
        )
    return {label: bundles[label] for label in labels}


def _distinct(arms: Sequence[CampaignArm]) -> list[CampaignArm]:
    """The arms, each once by variant key, the first naming it kept, in the order given."""
    seen: set[str] = set()
    found: list[CampaignArm] = []
    for arm in arms:
        if arm.variant_key not in seen:
            seen.add(arm.variant_key)
            found.append(arm)
    return found


def _candidates(campaign: EvalCampaign, arms: Sequence[CampaignArm]) -> list[CampaignArm]:
    """The candidate arms, each once by variant key, in the order given; never the control."""
    control = campaign.control
    seen = {control.variant_key} if control is not None else set()
    found: list[CampaignArm] = []
    for arm in arms:
        if arm.role == "candidate" and arm.variant_key not in seen:
            seen.add(arm.variant_key)
            found.append(arm)
    return found


def _answer_splits(
    campaign: EvalCampaign, bundles: Mapping[str, AnalysisContextBundle], arms: Sequence[CampaignArm]
) -> list[AnswerSplit]:
    """Each arm not read as an arm on an aspect, with the coordinate that keeps it from it, aspect by aspect, in the
    arms' order: an arm split on the answering model or on a host measure's definition
    (:func:`~threetears.evals.analysis.cells.split_arms`), and, where the aspect's runs were not all read under one
    definition, an arm whose one cell shares no test setup with the control's."""
    splits: list[AnswerSplit] = []
    for aspect in campaign.aspects:
        bundle = bundles[aspect.label]
        held = split_arms(bundle.cells)
        served = {reading.variant_key: reading for reading in bundle.arm_served_models}
        unrecorded_definitions = {
            cell.variant_key for cell in bundle.cells if MEASURE_DEFINITIONS_DIMENSION in cell.unknown_dimensions
        }
        control = _bundle_control(bundle)
        ran = {cell.variant_key for cell in bundle.cells}
        for arm in arms:
            answered = served.get(arm.variant_key)
            for coordinate, cells in held.get(arm.variant_key, {}).items():
                on_served = coordinate == "served_model"
                splits.append(
                    AnswerSplit(
                        aspect=aspect.label,
                        arm=arm.variant_key,
                        arm_label=arm.label,
                        cells=cells,
                        served_models=sorted(answered.served_models) if on_served and answered is not None else [],
                        unrecorded=(
                            answered is not None and answered.n_unrecorded > 0
                            if on_served
                            else arm.variant_key in unrecorded_definitions
                        ),
                        coordinate=coordinate,
                    )
                )
            if (
                arm.variant_key not in held
                and arm.variant_key in ran
                and control is not None
                and arm.variant_key != control
                and control not in held
                and unread_arms(bundle.cells, control, arm.variant_key, definitions_moved=definitions_moved(bundle))
            ):
                # One cell each, and no test setup in common: read under another definition than the control's, or
                # under none recorded on either side.
                splits.append(
                    AnswerSplit(
                        aspect=aspect.label,
                        arm=arm.variant_key,
                        arm_label=arm.label,
                        cells=1,
                        unrecorded=bool({arm.variant_key, control} & unrecorded_definitions),
                        coordinate="measure_definition",
                    )
                )
    return splits


def _shared_rigs(bundle: AnalysisContextBundle, first: str, second: str) -> list[str]:
    """The test setups both arms ran under on the aspect, in the bundle's order of cells."""
    theirs = {cell.apparatus_class_id for cell in bundle.cells if cell.variant_key == second}
    return [
        rig
        for rig in dict.fromkeys(c.apparatus_class_id for c in bundle.cells if c.variant_key == first)
        if rig in theirs
    ]


def _paired_cases(rate: RateReading, fewest: int | None) -> int | None:
    """The cases a rate reads case by case, where the arms' own counts do not say it: None where that is every usable
    case of the arm with ``fewest``, or no per-case shares were read; 0 where the arms' cases do not pair."""
    if rate.samples is None:
        return None
    paired = len(rate.samples[0]) if rate.paired else 0
    return None if paired == fewest else paired


def _rig_read(rate: RateReading, rigs: Sequence[str]) -> str | None:
    """The rig a rate's shares were read under, said only where the arms shared more than one."""
    return rate.rig if len(rigs) > 1 else None


def _no_interval(first: str, second: str, rigs: Sequence[str]) -> str:
    """Why no interval was read: no rig both arms ran under, or too few cases with a usable trial on the one read."""
    if not rigs:
        return f"no interval could be read: {first} and {second} ran under no test setup in common"
    return "no interval could be read: a side has fewer than two cases with a usable trial"


def _level(level: float) -> SaidFigure:
    """An interval's level, held as a share, which a reason states in percent (``95%``, ``98.33%``)."""
    return SaidFigure(level, "level")


#: Why a pass rate the aspect is not decided on is called nothing, for a candidate's change and for a choice's pair.
_LEAD_SAID = "{what} is a lead: this aspect is not decided on its pass rate, so it is not called {called}"


def _row_reason(row: _Row, reading: ShownReading, gain_level: float | None, drop_level: float | None) -> Said:
    """Why ``row`` reads as ``reading``, its gains and its drops read at the levels their families read them at (None
    where a family holds no such row): :func:`_reason` on the floor's own readings at those levels."""
    within_reason = row.drop_verdict(INTERVAL_LEVEL)[1] if row.drop_tested() else Said()
    drop_reason = row.drop_verdict(drop_level)[1] if drop_level is not None else Said()
    return _reason(
        row,
        reading,
        gain_level or row.rate.confidence or INTERVAL_LEVEL,
        drop_level or INTERVAL_LEVEL,
        drop_reason,
        within_reason,
    )


def reading_reason(reading: AspectReading, bundle: AnalysisContextBundle, *, control_label: str) -> Said:
    """Why one row reads as it does, read again from its aspect's evidence with its figures held as numbers, so a page
    states it in its own forms (:meth:`~threetears.evals.analysis.report.forms.PageForms.said`) where the readings
    freeze it as text (:attr:`AspectReading.reason`, which the campaign's fingerprint reads). The same sentence the
    readings froze, from the same evidence, at the levels the row records, each arm named as ``reading`` and
    ``control_label`` name it (a page's relabelled readings name each by its printed name).

    :param reading: The row, as read (relabelled for print or not).
    :param bundle: The evidence of the row's aspect, the bundle the row was read from.
    :param control_label: What the sentence calls the control.
    :return: The reason.
    :raises ValueError: The bundle reads another aspect, its control did not run, or it holds no pass rate for the
        row's two arms: no row was read from it.
    """
    control_key = _bundle_control(bundle)
    if bundle.aspect != reading.aspect or control_key is None:
        raise ValueError(f"the bundle of aspect {bundle.aspect!r} holds no row of aspect {reading.aspect!r}")
    base = floor_readings(bundle, control_key, reading.arm)
    rate = base.pass_rate()
    if rate is None:
        raise ValueError(f"the bundle of aspect {bundle.aspect!r} holds no pass rate for {reading.arm_label}")
    row = _Row(
        aspect=reading.aspect,
        margin=reading.margin,
        control_key=control_key,
        control_label=control_label,
        arm_key=reading.arm,
        arm_label=reading.arm_label,
        base=base,
        rate=rate,
        confirmatory=reading.confirmatory,
        rigs=_shared_rigs(bundle, control_key, reading.arm),
        levels={},
        drops={},
        depths=_depths(bundle),
        decides=not _is_a_lead(bundle, reading.arm),
    )
    return _row_reason(row, reading.reading, reading.gain_confidence, reading.drop_confidence)


def reading_projection(reading: AspectReading, bundle: AnalysisContextBundle) -> SampleProjection | None:
    """The cases that would settle one row left unclear against its margin, read again from its aspect's evidence by
    the rule a rerun is sized by now, so a page states that count whatever build froze the row: one that sized a coin
    toss stored about half of it (:attr:`AspectReading.projection`). For a row this build read, the row's own.

    :param reading: The row, as read (relabelled for print or not).
    :param bundle: The evidence of the row's aspect, the bundle the row was read from.
    :return: The projection; None for a settled row, one on an aspect with no margin, and where nothing can be
        projected.
    """
    control = _bundle_control(bundle)
    if reading.reading != "unclear" or reading.margin is None or reading.within_interval is None or control is None:
        return None
    base = floor_readings(bundle, control, reading.arm)
    rate, run_cases = base.pass_rate(), base.run_cases()
    if rate is None or not run_cases:
        return None
    per_case = case_cost_usd(bundle, (control, reading.arm))
    return project_rate(rate, cases=run_cases, margin=reading.margin, per_case_usd=per_case)


def open_on_unread(
    reading: AspectReading | PairReading, bundle: AnalysisContextBundle
) -> list[Literal["zero", "margin"]]:
    """What a row or a pair left open would be shown to be on the trials that were read alone, and is not with the
    others: which way the change goes (``zero``), or which side of the row's margin it is on (``margin``). More cases
    alike settle neither, so no size is stated for one.

    :param reading: The row or the pair, as read.
    :param bundle: The evidence of its aspect, the bundle it was read from.
    :return: Each line it would be settled against, zero first; empty where every trial was read, and where the trials
        not read are not what keeps it open.
    """
    if not any(contrast.unknown_passes for contrast in bundle.floor_contrasts):
        return []
    if isinstance(reading, PairReading):
        first, second = sorted((reading.first, reading.second))
        settled, level = reading.ahead is not None, reading.confidence
    else:
        control = _bundle_control(bundle)
        if control is None:
            return []
        first, second = control, reading.arm
        settled, level = reading.reading != "unclear", reading.gain_confidence
    rate = floor_readings(bundle, first, second).pass_rate()
    if settled or rate is None or rate.unknown is None:
        return []
    read = rate if level is None else replace(rate, interval=rate.interval_at(level), confidence=level)
    found: list[Literal["zero", "margin"]] = [] if read.held_open(first, second) is None else ["zero"]
    if isinstance(reading, AspectReading) and reading.margin is not None:
        projection = reading_projection(reading, bundle)
        within = projection is not None and projection.if_observed.kind == "unread"
        alone = rate.known()
        past = replace(alone, interval=alone.interval_at(reading.drop_confidence or INTERVAL_LEVEL)).least_drop()
        if within or (past is not None and past > reading.margin):
            found.append("margin")
    return found


def projection_by_repeats(reading: AspectReading, bundle: AnalysisContextBundle) -> SampleProjection | None:
    """One row's projection as a version 3 campaign fingerprint digested it, read again from its aspect's evidence: the
    counts at which the interval on these cases, repeated, clears the margin
    (:func:`~threetears.evals.analysis.floors.project_rate_by_repeats`), priced over every arm the aspect ran.

    :param reading: The row, as read.
    :param bundle: The evidence of the row's aspect.
    :return: The projection; None where nothing can be projected.
    """
    control = _bundle_control(bundle)
    if reading.margin is None or control is None:
        return None
    base = floor_readings(bundle, control, reading.arm)
    rate, fewest = base.pass_rate(), base.fewest_cases()
    if rate is None or not fewest:
        return None
    projection = project_rate_by_repeats(rate, cases=fewest, margin=reading.margin)
    spent, most = [board.test_cost_usd for board in bundle.scoreboard], max(board.cases for board in bundle.scoreboard)
    if projection is None or not most or any(cost is None for cost in spent):
        return projection
    return replace(projection, per_case_usd=sum(cost or 0.0 for cost in spent) / most)


def _reason(
    row: _Row, reading: ShownReading, gain_level: float, drop_level: float, drop_reason: Said, within_reason: Said
) -> Said:
    """Why a row reads as it does, in one sentence naming the arms: for ``worse`` the drop family's reason at the
    row's level, for ``within_margin`` the floor's reason at the nominal level, and for an unclear row with a margin
    whose interval reaches both sides, the floor's reason for what keeps the drop from being shown within it. Its
    figures are held as numbers; the readings freeze it as text (:meth:`~threetears.evals.analysis.said.Said.
    stored`)."""
    arm, control = row.arm_label, row.control_label
    if reading == "better":
        return Said.of(f"{arm}'s gain over {control} is shown: its whole interval is above zero")
    if reading == "worse":
        return drop_reason or Said.of(f"{arm}'s drop below {control} is shown: its whole interval is below zero")
    if reading == "within_margin" and not row.decides:
        return within_reason
    if reading == "within_margin":
        nominal, corrected = row.at(INTERVAL_LEVEL), row.at(gain_level)
        if corrected.interval is not None and corrected.interval[0] > 0:
            # Its gain clears zero at the level its family read it at: only the lost trials keep it from better.
            return within_reason + "; its gain clears zero, but the lost trials could still take it back"
        if nominal.interval is not None and nominal.interval[0] > 0:
            return Said.of(
                within_reason,
                "; its gain clears zero at ",
                _level(INTERVAL_LEVEL),
                ", not at the ",
                _level(gain_level),
                f" its gains are read at, corrected across {arm}'s aspects",
            )
        return within_reason
    fewest = row.fewest()
    rate = row.at(gain_level)
    if rate.interval is None:
        return Said.of(_no_interval(arm, control, row.rigs))
    if fewest is None:
        return Said.of("the usable cases were not counted on both arms")
    if fewest < _CASE_FLOOR:
        return Said.of(f"{fewest} cases are too few: an interval is read only from {_CASE_FLOOR} independent cases")
    if not row.decides:
        return Said.of(_LEAD_SAID.format(what=f"{arm}'s change", called="better or worse"))
    if rate.interval[0] > 0:
        return Said.of(f"{arm}'s gain clears zero, but the lost trials could still take it back")
    if (held_open := rate.held_open(control, arm) or row.at(drop_level).held_open(control, arm)) is not None:
        return Said.of(held_open)
    if (unread := row.rate.unknown) is not None and row.margin is not None:
        within, past = row.rate.known().held_worst_drop(), row.at(drop_level).known().least_drop()
        if (within is not None and within <= row.margin) or (past is not None and past > row.margin):
            return Said.of(
                unknown_passes_said(
                    control,
                    arm,
                    unknown=(unread.control, unread.contrast),
                    ran=(unread.control_ran, unread.contrast_ran),
                    whole_pass=True,
                )
            )
    if row.against_zero:
        # A superiority question: each direction against zero, at the level its family read it at.
        at_nominal = row.at(INTERVAL_LEVEL).interval or rate.interval
        if _high(row.at(drop_level)) < 0:
            return Said.of(f"{arm}'s drop clears zero, but the lost trials could still take it back")
        for side, cleared, level in (("drop", at_nominal[1] < 0, drop_level), ("gain", at_nominal[0] > 0, gain_level)):
            if cleared:
                return Said.of(
                    f"{arm}'s {side} clears zero at ",
                    _level(INTERVAL_LEVEL),
                    ", not at the ",
                    _level(level),
                    f" its {side}s are read at, corrected across {arm}'s aspects",
                )
        # Frozen with an analysis's readings (its frame), so its words stay as stored: a page states it as a reason, in
        # the glossary's words (report.words.reason_words).
        return Said.of(f"its interval reaches zero, so {arm} and {control} are not separated")
    if row.margin is None:
        if rate.interval[1] < 0:
            return Said.of(
                f"{arm}'s drop is shown on its interval, but no margin was declared, so it is never shown worse"
            )
        return Said.of("its interval reaches zero, and no margin was declared to show a drop against")
    points = SaidFigure(row.margin, "margin")
    if _high(row.at(drop_level)) < -row.margin / 100:
        return Said.of(
            f"{arm}'s drop is past the margin on its interval, but the lost trials could still bring it within"
        )
    if _high(row.at(drop_level)) < 0:
        return Said.of(f"{arm}'s drop is shown, but not past the ", points, "-point margin on its whole interval")
    if within_reason:
        return "its interval reaches zero, and " + within_reason
    return Said.of("its interval reaches zero and does not lie past the ", points, "-point margin")


def campaign_readings(
    campaign: EvalCampaign,
    bundles: Mapping[str, AnalysisContextBundle],
    *,
    arms: Sequence[CampaignArm],
) -> CampaignReadings:
    """What code reads off a campaign, by its kind (:func:`campaign_kind`, over ``arms``).

    **No rate where nothing can fail a trial.** An aspect nothing graded can fail a trial on reads no pass rate in any
    kind, since every answered trial passes; where an arm failed to answer some trial, its rate is read as the share
    answered, and pages name it so (:func:`~threetears.evals.analysis.bundle.trials.reads_answered`).

    **A change.** Per aspect and candidate, the aspect's pass rate
    (:func:`~threetears.evals.analysis.floors.aspect_pass_rate`): the change in points, shown better, shown
    worse or unclear, read by the step-down on intervals the module describes, Holm across each candidate's aspects
    at :data:`~threetears.evals.analysis.stats.SIGNIFICANCE_ALPHA`, or at α/L where an aspect's design plans ``L`` looks
    (the largest plan among them, :func:`~threetears.evals.analysis.significance.looks_alpha`), gains and drops apart;
    nothing corrects across candidates. An aspect with no margin that a question asks is read against zero both ways (a superiority
    question: shown better, shown worse or unclear); one asked nothing is never shown worse and tests no drop. A row neither shown better nor shown worse reads ``within_margin`` where
    the floor's own reading of its pass rate against the margin, at the nominal level, is ``held`` (read, as a floor's
    is, at the level a plan of looks tightens it to). An unclear row
    with a margin carries the cases at which four reruns in five would show the candidate within it
    (:func:`~threetears.evals.analysis.floors.project_rate`, at the nominal level, as a floor's are).
    Per floor and candidate, :func:`~threetears.evals.analysis.floors.evaluate_floor`, at the nominal level
    with no correction. A row is confirmatory where the campaign asks that aspect a question (the bundle's
    ``question_declared``), whenever it was asked: a criterion set after the aspect's readings were visible reads as
    one set before them, and the bundle discloses it (``reading_scope.late_criteria``).

    A candidate that did not run on an aspect, or an aspect its control did not run on, has no row there. Nor has an
    arm whose results there were answered by more than one candidate model, or any candidate where the control's
    were (``answer_splits``): its cells hold one answering model each and are read per model in the aspect's bundle,
    so no change, interval, verdict, floor or pair is read for the arm, never one cell's beside counts that pool them. Each row's
    change and intervals are read on one rig's per-case shares, named where both arms ran under several.

    **A choice** (no control, two or more arms) reads no row and no floor: every pair of arms on every aspect both ran
    on, the difference and the arm shown ahead, by one step-down over every pair × aspect. **A measurement** (one arm,
    a control alone among them) reads no row, pair or floor: each aspect's measures for its arm. **Every kind** reads
    each arm against each absolute bar the bundle adjudicated.

    :param campaign: The campaign.
    :param bundles: Each aspect's evidence, keyed by its label: one per aspect, each assembled for it.
    :param arms: The campaign's arms as read (:func:`~threetears.evals.analysis.campaigns.campaign_arms`: the named,
        then the derived candidates). Required: a change whose candidates are derived from its runs names only its
        control, so the named arms alone would read it as a measurement.
    :return: The readings, a change's or a choice's with every arm's figures across aspects
        (``aggregate``).
    :raises RefusedInput: An aspect has no bundle, a bundle is keyed by a label the campaign does not hold, or a bundle
        reads another aspect than the one it is keyed by.
    """
    checked = _checked_bundles(campaign, bundles)
    every = _distinct(arms)
    kind = campaign_kind(every)
    # A candidate's gains and drops are one family across its aspects, read again whenever any of them is: under the
    # largest plan of looks among them each look reads at α/L, so the family's error holds over every planned look
    # whose size was fixed before its data (over planner-sized extends, only where `plan_kept` shows it).
    plans = [bundle.reading_scope.looks.planned for bundle in checked.values() if bundle.reading_scope.looks]
    plan = max((looks for looks in plans if looks is not None and looks > 1), default=None)
    alpha = looks_alpha(plan)
    look_alpha = alpha if plan is not None else None
    labels = [aspect.label for aspect in campaign.aspects]
    bars = _bar_statuses(campaign, checked, every)
    control = campaign.control or next((arm for arm in every if arm.role == "control"), None)
    memo = _Floors()
    splits = _answer_splits(campaign, checked, every)
    if kind != "change" or control is None:
        return _aggregated(
            CampaignReadings(
                campaign_id=campaign.id,
                alpha=SIGNIFICANCE_ALPHA,
                look_alpha=look_alpha,
                planned_looks=plan,
                control=None,
                control_label="",
                aspects=labels,
                readings=[],
                floors=[],
                kind=kind,
                pairs=_pair_readings(campaign, checked, every, alpha, memo) if kind == "choice" else [],
                bars=bars,
                measures=_measure_readings(campaign, checked, every) if kind == "measurement" else [],
                answer_splits=splits,
            ),
            checked,
            memo,
        )
    candidates = _candidates(campaign, every)
    rows: list[_Row] = []
    # The candidates read on an aspect with no rate, which no row holds: their floors are read off these.
    unrated: list[tuple[str, CampaignArm, FloorReadings]] = []
    for aspect in campaign.aspects:
        bundle = checked[aspect.label]
        control_key = _bundle_control(bundle)
        if control_key is None:
            continue
        # Where nothing the aspect grades can fail a trial, its pass rate counts every answered trial as passed: no row
        # reads it, and it spends none of the family's error, unless an arm failed to answer some trial, where the rate
        # is the share answered and its row compares that (``reads_answered``). Its floors are read all the same.
        rated = reads_a_rate(bundle)
        for arm in candidates:
            if arm.variant_key == control_key:
                continue
            rate = memo.pass_rate(bundle, control_key, arm.variant_key)
            if rate is None:
                continue
            if not rated:
                unrated.append((aspect.label, arm, memo.readings(bundle, control_key, arm.variant_key)))
                continue
            rows.append(
                _Row(
                    aspect=aspect.label,
                    margin=aspect.margin,
                    control_key=control_key,
                    control_label=control.label,
                    arm_key=arm.variant_key,
                    arm_label=arm.label,
                    base=memo.readings(bundle, control_key, arm.variant_key),
                    rate=rate,
                    confirmatory=bundle.question_declared,
                    rigs=_shared_rigs(bundle, control_key, arm.variant_key),
                    levels={},
                    drops={},
                    depths=_depths(bundle),
                    decides=not _is_a_lead(bundle, arm.variant_key),
                )
            )

    def gain_kept(row: _Row) -> bool:
        return row.decides and row.rate.interval is not None

    def drop_kept(row: _Row) -> bool:
        return row.decides and row.drop_tested()

    gains = _decided(rows, gain_kept, lambda index, level: rows[index].gain_shown(level), alpha)
    drops = _decided(rows, drop_kept, lambda index, level: rows[index].drop_shown(level), alpha)
    gain_holm = _holm(rows, gain_kept, gains, alpha)
    drop_holm = _holm(rows, drop_kept, drops, alpha)
    readings: list[AspectReading] = []
    for index, row in enumerate(rows):
        gain, drop = gains.get(index), drops.get(index)
        gained, dropped = gain is not None and gain.shown, drop is not None and drop.shown
        # The nominal level's reading is the floor's own: held is the drop shown within the margin, uncorrected.
        within = row.drop_verdict(INTERVAL_LEVEL)[0] if row.drop_tested() else "unclear"
        # A gain and a drop past the margin on one estimate's two intervals would contradict each other; should the
        # two ever both be shown, neither is claimed.
        reading: ShownReading
        if gained != dropped:
            reading = "better" if gained else "worse"
        elif not gained and within == "held":
            reading = "within_margin"
        else:
            reading = "unclear"
        # A lead is in no family: its interval is read on its own, at the level one look is read at.
        gain_level = gain.level if gain is not None else 1.0 - alpha if row.rate.interval is not None else None
        drop_level = drop.level if drop is not None else None
        gain_rate = row.at(gain_level) if gain_level is not None else None
        drop_rate = row.at(drop_level) if drop_level is not None else None
        # Read at the level its held is read at: the nominal one, or under a plan of looks the tighter one, which the
        # cases projected are read at too, so both are the ones the reading rests on.
        within_rate = (
            row.within(looks_confidence(INTERVAL_LEVEL, row.rate.looks))
            if row.drop_tested() and row.margin is not None
            else None
        )
        run_cases = row.base.run_cases()
        projection = (
            project_rate(
                row.rate,
                cases=run_cases,
                margin=row.margin,
                per_case_usd=case_cost_usd(checked[row.aspect], (row.control_key, row.arm_key)),
            )
            if reading == "unclear" and within_rate is not None and row.margin is not None and run_cases
            else None
        )
        readings.append(
            AspectReading(
                aspect=row.aspect,
                arm=row.arm_key,
                arm_label=row.arm_label,
                change=row.rate.change(),
                rig=_rig_read(row.rate, row.rigs),
                gain_interval=_points(gain_rate),
                gain_confidence=gain_level,
                drop_interval=_points(drop_rate),
                drop_confidence=drop_level,
                within_interval=_points(within_rate),
                gain_p=gain.p if gain is not None else None,
                gain_p_holm=gain_holm.get(index),
                drop_p=drop.p if drop is not None else None,
                drop_p_holm=drop_holm.get(index),
                reading=reading,
                margin=row.margin,
                control_cases=row.base.control_cases or 0,
                arm_cases=row.base.candidate_cases or 0,
                control_passed=row.rate.control_passed,
                control_trials=row.rate.control_n,
                arm_passed=row.rate.candidate_passed,
                arm_trials=row.rate.candidate_n,
                projection=projection,
                reason=_row_reason(row, reading, gain_level, drop_level).stored(),
                confirmatory=row.confirmatory,
                control_depth=row.depths.get(row.control_key),
                arm_depth=row.depths.get(row.arm_key),
                depth_differs=_depth_differs(row.rate),
                paired_cases=_paired_cases(row.rate, row.base.fewest_cases()),
                precision=_precision(row.rate, (row.control_key, row.arm_key)),
            )
        )
    floors = [
        evaluate_floor(floor, base, arm=arm_key, arm_label=arm_label, control_label=control.label)
        for floor in campaign.floors
        for aspect_label, arm_key, arm_label, base in [
            *((row.aspect, row.arm_key, row.arm_label, row.base) for row in rows),
            *((label, arm.variant_key, arm.label, base) for label, arm, base in unrated),
        ]
        if aspect_label == floor.aspect
    ]
    return _aggregated(
        CampaignReadings(
            campaign_id=campaign.id,
            alpha=SIGNIFICANCE_ALPHA,
            look_alpha=look_alpha,
            planned_looks=plan,
            control=control.variant_key,
            control_label=control.label,
            aspects=labels,
            readings=readings,
            floors=floors,
            kind=kind,
            bars=bars,
            answer_splits=splits,
        ),
        checked,
        memo,
    )


# =============================================================================
# A choice, its bars and a measurement
# =============================================================================


@dataclass
class _Pair:
    """One pair of a choice on one aspect while it is read: the two arms in the campaign's order, and the pass rate
    as the bundle carries it, the arm first in variant-key order its ``control``."""

    aspect: str
    first: CampaignArm
    second: CampaignArm
    flipped: bool
    base: FloorReadings
    rate: RateReading
    confirmatory: bool
    rigs: list[str]
    levels: dict[float, RateReading]
    depths: Mapping[str, Depth | None]
    decides: bool

    def at(self, confidence: float) -> RateReading:
        """The pass rate's bounded interval at ``confidence``, computed once per level."""
        if confidence == self.rate.confidence or self.rate.samples is None:
            return self.rate
        if confidence not in self.levels:
            interval = self.rate.interval_at(confidence)
            self.levels[confidence] = replace(self.rate, interval=interval, confidence=confidence)
        return self.levels[confidence]

    def leader(self, confidence: float) -> CampaignArm | None:
        """The arm shown ahead at ``confidence``, by the rules a candidate's gain is read by, either way round: every
        arm at the case floor, the interval wholly one side of zero, and still so with every lost trial given its
        worst outcome for the arm ahead. None where neither is."""
        rate = self.at(confidence)
        fewest = self.base.fewest_cases()
        if rate.interval is None or fewest is None or fewest < _CASE_FLOOR:
            return None
        least, most = rate.drop_bounds()
        # The rate reads the arm second in key order minus the first.
        later, earlier = (self.first, self.second) if self.flipped else (self.second, self.first)
        if rate.interval[0] > 0 and most < 0:
            return later
        if rate.interval[1] < 0 and least > 0:
            return earlier
        return None


def _pair_readings(
    campaign: EvalCampaign,
    bundles: Mapping[str, AnalysisContextBundle],
    arms: Sequence[CampaignArm],
    alpha: float,
    memo: _Floors,
) -> list[PairReading]:
    """Every pair of a choice's arms on every aspect both ran on: the difference, its interval and which arm is shown
    ahead, by one step-down over every pair × aspect (a pair has no direction, so one family, not two)."""
    pairs: list[_Pair] = []
    for aspect in campaign.aspects:
        bundle = bundles[aspect.label]
        if not reads_a_rate(bundle):
            # Nothing it grades can fail a trial and every arm answered, so a pass rate there tells no arm ahead.
            continue
        ran = {board.variant_key for board in bundle.scoreboard}
        present = [arm for arm in arms if arm.variant_key in ran]
        decides = not _choice_is_a_lead(bundle)
        for index, first in enumerate(present):
            for second in present[index + 1 :]:
                flipped = first.variant_key > second.variant_key
                low, high = (second, first) if flipped else (first, second)
                rate = memo.pass_rate(bundle, low.variant_key, high.variant_key)
                if rate is None:
                    continue
                pairs.append(
                    _Pair(
                        aspect=aspect.label,
                        first=first,
                        second=second,
                        flipped=flipped,
                        base=memo.readings(bundle, low.variant_key, high.variant_key),
                        rate=rate,
                        confirmatory=bundle.question_declared,
                        rigs=_shared_rigs(bundle, low.variant_key, high.variant_key),
                        levels={},
                        depths=_depths(bundle),
                        decides=decides,
                    )
                )
    family = [index for index, pair in enumerate(pairs) if pair.decides and pair.rate.interval is not None]
    decided = _step_down(family, lambda index, level: pairs[index].leader(level) is not None, alpha)
    adjusted = _snapped(family, holm_adjust([decided[index].p for index in family]), decided, alpha)
    read: list[PairReading] = []
    for index, pair in enumerate(pairs):
        decision = decided.get(index)
        # A lead is in no family: its interval is read on its own, at the level one look is read at.
        level = decision.level if decision is not None else None if pair.rate.interval is None else 1.0 - alpha
        rate = pair.rate if level is None else pair.at(level)
        leader = pair.leader(decision.level) if decision is not None and decision.shown else None
        sign = -1.0 if pair.flipped else 1.0
        # The rate reads the arm second in key order minus the first; the pair reads its first arm minus its second.
        interval = (
            None
            if rate.interval is None
            else tuple(sorted((-sign * 100 * rate.interval[0], -sign * 100 * rate.interval[1])))
        )
        firsts = (rate.candidate_passed, rate.candidate_n) if pair.flipped else (rate.control_passed, rate.control_n)
        seconds = (rate.control_passed, rate.control_n) if pair.flipped else (rate.candidate_passed, rate.candidate_n)
        cases = (pair.base.control_cases or 0, pair.base.candidate_cases or 0)
        first_cases, second_cases = (cases[1], cases[0]) if pair.flipped else cases
        read.append(
            PairReading(
                aspect=pair.aspect,
                first=pair.first.variant_key,
                first_label=pair.first.label,
                second=pair.second.variant_key,
                second_label=pair.second.label,
                # The rate reads the arm second in key order minus the first.
                change=-sign * rate.change(),
                rig=_rig_read(rate, pair.rigs),
                interval=None if interval is None else (interval[0], interval[1]),
                confidence=level,
                p=decision.p if decision is not None else None,
                p_holm=adjusted.get(index),
                ahead=leader.variant_key if leader is not None else None,
                ahead_label=leader.label if leader is not None else None,
                reason=_pair_reason(pair, leader, rate),
                confirmatory=pair.confirmatory,
                first_cases=first_cases,
                second_cases=second_cases,
                first_passed=firsts[0],
                first_trials=firsts[1],
                second_passed=seconds[0],
                second_trials=seconds[1],
                first_depth=pair.depths.get(pair.first.variant_key),
                second_depth=pair.depths.get(pair.second.variant_key),
                depth_differs=_depth_differs(pair.rate),
                paired_cases=_paired_cases(pair.rate, pair.base.fewest_cases()),
                # The rate reads the arm first in key order as its control.
                precision=_precision(pair.rate, tuple(sorted((pair.first.variant_key, pair.second.variant_key)))),
            )
        )
    return read


def _pair_reason(pair: _Pair, leader: CampaignArm | None, rate: RateReading) -> str:
    """Why a pair reads as it does, in one sentence naming both arms."""
    first, second = pair.first.label, pair.second.label
    if leader is not None:
        behind = second if leader is pair.first else first
        return f"{leader.label} is ahead of {behind}: the whole interval on the difference is one side of zero"
    fewest = pair.base.fewest_cases()
    if rate.interval is None:
        return _no_interval(first, second, pair.rigs)
    if fewest is not None and fewest < _CASE_FLOOR:
        return f"{fewest} cases are too few: an interval is read only from {_CASE_FLOOR} independent cases"
    if not pair.decides:
        return _LEAD_SAID.format(what=f"the difference between {first} and {second}", called="ahead either way")
    if rate.interval[0] > 0 or rate.interval[1] < 0:
        return f"the interval between {first} and {second} clears zero, but the lost trials could still close it"
    # The rate reads the arm second in key order minus the first.
    if (held_open := rate.held_open(*((second, first) if pair.flipped else (first, second)))) is not None:
        return held_open
    return f"no separation: the interval between {first} and {second} reaches zero"


#: What each bar decision reads as, and why.
_BAR_STATES: dict[str, tuple[BarState, str]] = {
    "cleared": ("met", "its whole interval is on the good side of the bar"),
    "missed": ("missed", "its whole interval is on the bad side of the bar"),
    "undecided": ("unclear", "its interval straddles the bar"),
    "no_interval": ("unclear", "too few observations for an interval"),
    "no_data": ("unclear", "no observation of it"),
}


#: Why a bar is unclear whose interval clears it: the arm failed trials that its measure, with no range, leaves out.
_HELD_OPEN_BY_FAILURES = "its whole interval is on the good side of the bar, but only over the trials that were read"


#: How a bar's reason says where an arm stands.
_BAR_VERBS: dict[BarState, str] = {"met": "meets", "missed": "misses", "unclear": "is unclear on"}


def _bar_reason(arm: str, status: BarState, measure: str, why: str) -> str:
    """One arm against one bar, in one plain sentence: ``v2 misses the bar on cost: its whole interval …``."""
    return f"{arm} {_BAR_VERBS[status]} the bar on {measure}: {why}"


def _bar_statuses(
    campaign: EvalCampaign, bundles: Mapping[str, AnalysisContextBundle], arms: Sequence[CampaignArm]
) -> list[BarStatus]:
    """Every arm against every absolute bar on every aspect, as the bundle adjudicated it (``bar_adjudications``),
    never computed again. An arm read under several rigs misses a bar where any rig misses it, meets it where every
    rig meets it, and is otherwise unclear."""
    labels = {arm.variant_key: arm.label for arm in arms}
    statuses: list[BarStatus] = []
    for aspect in campaign.aspects:
        for bar in bundles[aspect.label].bar_adjudications:
            if bar.state != "adjudicated":
                continue
            by_arm: dict[str, list[BarVerdict]] = {}
            for verdict in bar.verdicts:
                by_arm.setdefault(verdict.variant_key, []).append(verdict)
            order = [arm.variant_key for arm in arms if arm.variant_key in by_arm]
            order += [key for key in by_arm if key not in order]
            for key in order:
                verdicts = by_arm[key]
                decisions = [verdict.decision for verdict in verdicts]
                decided = (
                    "missed"
                    if "missed" in decisions
                    else "cleared"
                    if all(decision == "cleared" for decision in decisions)
                    else next(decision for decision in decisions if decision != "cleared")
                )
                shown = next(verdict for verdict in verdicts if verdict.decision == decided)
                status = _BAR_STATES[decided][0]
                label = labels.get(key, f"arm {key[:12]}")
                statuses.append(
                    BarStatus(
                        aspect=aspect.label,
                        arm=key,
                        arm_label=label,
                        measure=bar.measure_id,
                        bar=bar.threshold,
                        direction=bar.direction,
                        status=status,
                        value=shown.value,
                        interval=(shown.ci_low, shown.ci_high)
                        if shown.ci_low is not None and shown.ci_high is not None
                        else None,
                        margin=shown.margin,
                        decision=decided,
                    )
                )
    return statuses


def bar_unread(status: BarStatus, bundle: AnalysisContextBundle) -> tuple[int, int, int]:
    """The arm's trials that were not read on a bar's measure, over every rig it was read under.

    :param status: The arm against the bar.
    :param bundle: The evidence of its aspect.
    :return: How many its interval counts at both ends; how many it leaves out, as the measure declares no range; and
        how many of those the arm failed, where they keep the bar from being met
        (:class:`~threetears.evals.kernel.analysis_measures.BarVerdict`). All 0 where every trial was read.
    """
    verdicts = [
        verdict
        for bar in bundle.bar_adjudications
        if bar.measure_id == status.measure
        for verdict in bar.verdicts
        if verdict.variant_key == status.arm
    ]
    return (
        sum(one.n_unread for one in verdicts),
        sum(one.n_unread_left_out for one in verdicts),
        sum(one.n_failed_left_out for one in verdicts),
    )


def reading_name(bundle: AnalysisContextBundle, measure: str) -> str:
    """A reading's measure as a measurement's figures and a bar's reason name it, read when a page is rendered from
    the aspect's frozen catalog: the trials' own pass rate as ``pass rate``, a goal check by its expression, as code,
    any other measure as :func:`~threetears.evals.analysis.style.measure_name` names it by the catalog's reader name.
    The readings hold the measure by its key (:attr:`MeasureReading.measure`, :attr:`BarStatus.measure`), never a name,
    so renaming a measure moves no campaign fingerprint; a page that names a goal check by its declared display name
    reads :func:`~threetears.evals.analysis.style.measure_name_of` instead.

    :param bundle: The evidence of the reading's aspect.
    :param measure: The measure's key, as the readings hold it.
    :return: Its name.
    """
    if measure == PASSED_READING:
        return "pass rate"
    check = goal_check_of(measure)
    if check is not None:
        return code(check)
    descriptor = bundle.measure_catalog.get(measure)
    return measure_name(measure, descriptor.reader_name if descriptor is not None else None)


def _measure_readings(
    campaign: EvalCampaign, bundles: Mapping[str, AnalysisContextBundle], arms: Sequence[CampaignArm]
) -> list[MeasureReading]:
    """A measurement's measures on every aspect: each arm's pass rate where anything there can fail a trial, or its
    share answered where nothing can and it failed to answer some (:func:`~threetears.evals.analysis.bundle.trials.reads_a_rate`), its count over every rig with the Wilson
    interval on it, the cases the independent draws (:func:`~threetears.evals.analysis.stats.pooled_rate_interval`);
    then each measure each of its cells (one per rig) summarises with an interval, the summary's own, or with a
    standard error and no interval: a spend or a time with under five cases above zero, or a measure every case of
    which read zero, whose row a page keeps with the reason (:func:`measure_interval_withheld`; #1185: such a mean
    left the readings unsaid). A figure with neither is a derived one (an F1 over the cells) or a single case's, and
    is no reading. An arm whose results on an aspect were answered by more than one candidate model has no reading
    there (``answer_splits`` names it): its pass rate would pool the models its cells keep apart, and a cell's figure
    is one model's, not the arm's."""
    labels = {arm.variant_key: arm.label for arm in arms}
    found: list[MeasureReading] = []
    for aspect in campaign.aspects:
        bundle = bundles[aspect.label]
        # Where nothing the aspect grades can fail a trial and every arm answered, no pass rate is read there.
        graded = reads_a_rate(bundle)
        for board in bundle.scoreboard:
            if unread_arms(bundle.cells, board.variant_key):
                continue
            label = labels.get(board.variant_key, f"arm {board.variant_key[:12]}")
            if graded:
                found.append(
                    MeasureReading(
                        aspect=aspect.label,
                        arm=board.variant_key,
                        arm_label=label,
                        measure=PASSED_READING,
                        value=board.passed / board.usable if board.usable else None,
                        interval=pooled_rate_interval(board.passed, board.usable, cases=board.usable_cases),
                        passed=board.passed,
                        trials=board.usable,
                        cases=board.usable_cases,
                        higher_is_better=True,
                    )
                )
            for cell in bundle.cell_measures:
                if cell.variant_key != board.variant_key:
                    continue
                for summary in cell.measures.measures:
                    value = summary.rate if summary.rate is not None else summary.mean
                    stated = summary.ci_low is not None and summary.ci_high is not None
                    # A figure with no interval and no standard error is a derived one (an f1 over the cells) or one
                    # case's, not a reading to report. One with a standard error is a mean whose interval the engine
                    # withheld, and stays.
                    if value is None or not (stated or summary.sem is not None):
                        continue
                    found.append(
                        MeasureReading(
                            aspect=aspect.label,
                            arm=board.variant_key,
                            arm_label=label,
                            measure=summary.name,
                            rig=cell.apparatus_class_id,
                            value=value,
                            interval=(summary.ci_low, summary.ci_high)
                            if summary.ci_low is not None and summary.ci_high is not None
                            else None,
                            cases=summary.n_independent,
                            higher_is_better=summary.higher_is_better,
                        )
                    )
    return found


def measure_interval_withheld(reading: MeasureReading, bundle: AnalysisContextBundle) -> str | None:
    """Why a measure's reading states no interval, in the sentence its aspect's page gives
    (:func:`~threetears.evals.analysis.stats.interval_withheld`): read off the cell summary the reading was read off,
    so the campaign's row and the aspect's cell say one thing.

    :param reading: One arm's reading of a measure.
    :param bundle: The evidence of the reading's aspect.
    :return: The reason, with no closing stop; None where the reading states an interval, is the trials' pass rate,
        or its cell's summary carries no standard error.
    """
    if reading.interval is not None or reading.value is None or reading.measure == PASSED_READING:
        return None
    for cell in bundle.cell_measures:
        if cell.variant_key != reading.arm or cell.apparatus_class_id != reading.rig:
            continue
        for summary in cell.measures.measures:
            if summary.name == reading.measure and summary.sem is not None:
                return interval_withheld(summary.sem)
    return None


def _holm(
    rows: Sequence[_Row], keep: Callable[[_Row], bool], decided: Mapping[int, _Decision], alpha: float
) -> dict[int, float]:
    """Each row's p Holm-adjusted within its candidate's family: at most α exactly where the step-down showed it."""
    adjusted: dict[int, float] = {}
    for family in _families(rows, keep):
        adjusted.update(_snapped(family, holm_adjust([decided[index].p for index in family]), decided, alpha))
    return adjusted


def _snapped(
    family: Sequence[int], adjusted: Sequence[float], decided: Mapping[int, _Decision], alpha: float
) -> dict[int, float]:
    """Each row's Holm-adjusted p, a shown row's held to at most α: its p is ``α / k`` on the grid and Holm multiplies
    it back by ``k``, which in floating point can land a hair above α (``(0.05 / 11) * 11``), so a host filtering on
    ``p_holm <= α`` would disagree with the reading."""
    return {index: min(p, alpha) if decided[index].shown else p for index, p in zip(family, adjusted, strict=True)}


def _depths(bundle: AnalysisContextBundle) -> dict[str, Depth | None]:
    """Each arm's depth on the aspect, over every rig, as its scoreboard counts it."""
    return {board.variant_key: board.depth for board in bundle.scoreboard}


def _depth_differs(rate: RateReading) -> int | None:
    """The paired cases the two arms ran a different number of times; None unpaired or with no trials carried."""
    if not rate.paired or rate.trials is None:
        return None
    return sum(1 for first, second in zip(*rate.trials, strict=True) if first != second)


def _precision(rate: RateReading, keys: tuple[str, ...]) -> Precision | None:
    """What limits a pass rate's interval at the nominal level it was read at (:func:`~threetears.evals.analysis.
    depth.precision`), its sides named by ``keys`` in its samples' order; None with no per-case shares."""
    if rate.samples is None:
        return None
    return precision(
        rate.samples,
        rate.trials,
        passes=rate.passes,
        keys=(keys[0], keys[1]),
        interval=rate.interval,
        paired=rate.paired,
    )


def _points(rate: RateReading | None) -> tuple[float, float] | None:
    """A rate's interval in points, low then high; None with none."""
    if rate is None or rate.interval is None:
        return None
    return 100 * rate.interval[0], 100 * rate.interval[1]


# =============================================================================
# Across aspects
# =============================================================================

#: The normal quantile a two-sided interval at the nominal level spans either side of its mean, in standard errors.
_Z = NormalDist().inv_cdf(0.5 + INTERVAL_LEVEL / 2)

#: The values each figure across aspects can take, which its interval is clipped to: percent, points, dollars.
_RATE_BOUNDS = (0.0, 100.0)
_CHANGE_BOUNDS = (-100.0, 100.0)
_COST_BOUNDS = (0.0, math.inf)


def _aggregated(
    readings: CampaignReadings, bundles: Mapping[str, AnalysisContextBundle], memo: _Floors
) -> CampaignReadings:
    """The readings with every arm's figures across aspects read off them and the bundles, each pair's floor readings
    taken from ``memo``, where the readings left them."""
    return readings.model_copy(update={"aggregate": _aggregate(readings, bundles, memo)})


def _aggregate(
    readings: CampaignReadings, bundles: Mapping[str, AnalysisContextBundle], memo: _Floors
) -> CampaignAggregate | None:
    """Every arm's figures across a campaign's aspects, each aspect weighed alike: what each arm passes and what a
    reply costs it, and each change's candidate's change against the control.

    Read off the readings and the aspects' bundles alone, so a campaign bundle frozen before the aggregate was read
    gets the same one on reading it back. Each figure is the mean of the aspects' own, its interval the normal one
    on that mean at the nominal level, each aspect's standard error taken as independent of the others', clipped to
    the values the figure can take. A figure any aspect lacks, or lacks a standard error for, is withheld, naming
    those aspects: a mean over the rest would weigh them at nought. Descriptive only: nothing here is tested, and no
    figure decides a reading, a floor or a bar.

    :param readings: What code read off the campaign.
    :param bundles: Each aspect's evidence, keyed by its label.
    :param memo: Each pair's floor readings, read once.
    :return: The figures; None for a measurement, and where fewer than two arms were compared on any aspect.
    """
    if readings.kind == "change" and readings.control is not None:
        keys = [readings.control, *dict.fromkeys(row.arm for row in readings.readings)]
    elif readings.kind == "choice":
        keys = list(dict.fromkeys(key for pair in readings.pairs for key in (pair.first, pair.second)))
    else:
        return None
    labels = readings.aspects
    if len(keys) < 2 or not labels:
        return None
    weights = {label: 1 / len(labels) for label in labels}
    names = readings.arm_labels()
    held = {label: bundles[label] for label in labels if label in bundles}
    arms = []
    for key in keys:
        candidate = readings.kind == "change" and key != readings.control
        costs = {label: _cost_on(bundle, key) for label, bundle in held.items()}
        arms.append(
            ArmAggregate(
                arm=key,
                arm_label=names[key],
                pass_rate=_figure(
                    {label: _pass_rate_on(bundle, key) for label, bundle in held.items()}, weights, _RATE_BOUNDS
                ),
                change=_change_across(readings, held, key, weights, memo) if candidate else None,
                cost=_figure(costs, weights, _COST_BOUNDS),
                cheaper_on=_cost_sides(held, key, readings.control, below=True) if candidate else None,
                dearer_on=_cost_sides(held, key, readings.control, below=False) if candidate else None,
            )
        )
    return CampaignAggregate(weighting=AggregateWeighting(weights=weights), level=INTERVAL_LEVEL, arms=arms)


def _change_across(
    readings: CampaignReadings,
    held: Mapping[str, AnalysisContextBundle],
    key: str,
    weights: Mapping[str, float],
    memo: _Floors,
) -> AggregateFigure:
    """A candidate's change against the control across the aspects. Where some trials' pass is unknown its interval covers
    the change with every one of them failed and with every one passed, as each aspect's own does."""
    found = [
        _figure(
            {label: _change_on(readings, bundle, label, key, memo, way) for label, bundle in held.items()},
            weights,
            _CHANGE_BOUNDS,
        )
        for way in ("known", "at_worst", "at_best")
    ]
    return found[0].model_copy(update={"interval": covering_interval([figure.interval for figure in found])})


def _figure(
    on: Mapping[str, tuple[float, float] | None], weights: Mapping[str, float], bounds: tuple[float, float]
) -> AggregateFigure:
    """One figure across the aspects from each aspect's ``(value, standard error)``, or withheld naming the aspects
    lacking one."""
    if missing := [label for label in weights if on.get(label) is None]:
        return AggregateFigure(value=None, interval=None, missing=missing)
    read = {label: figure for label, figure in on.items() if figure is not None}
    mean = math.fsum(weights[label] * value for label, (value, _) in read.items())
    error = math.sqrt(math.fsum((weights[label] * spread) ** 2 for label, (_, spread) in read.items()))
    low, high = max(bounds[0], mean - _Z * error), min(bounds[1], mean + _Z * error)
    return AggregateFigure(value=mean, interval=(min(low, mean), max(high, mean)))


def _answered_nothing(bundle: AnalysisContextBundle, board: ArmScoreboard) -> bool:
    """Whether the arm answered nothing on the aspect: every trial of its a grader read was a failure to answer
    (``PassCount.none_answered``), so its raises, stored as misses, are no pass rate."""
    return pass_count(bundle, board).none_answered


def _board(bundle: AnalysisContextBundle, key: str) -> ArmScoreboard | None:
    """One arm's scoreboard entry on an aspect; None where it did not run there."""
    return next((board for board in bundle.scoreboard if board.variant_key == key), None)


def _pass_rate_on(bundle: AnalysisContextBundle, key: str) -> tuple[float, float] | None:
    """An arm's pass rate on an aspect in percent, its usable trials passed, and its standard error read off the
    Wilson interval with the cases as the draws; None where it ran no usable trial or fewer than two cases, or where
    its census counts more cases with a usable trial than usable trials, which no interval can be read over, and where
    the cells keep the arm apart on a coordinate of its identity (:func:`~threetears.evals.analysis.cells.unread_arms`):
    its count pools two models' or two definitions' trials; and where it answered nothing (:func:`_answered_nothing`),
    whose raises are stored as misses."""
    board = _board(bundle, key)
    if board is None or unread_arms(bundle.cells, key) or not board.usable or board.usable_cases > board.usable:
        return None
    if _answered_nothing(bundle, board):
        return None
    interval = pooled_rate_interval(board.passed, board.usable, cases=board.usable_cases)
    if interval is None:
        return None
    return 100 * board.passed / board.usable, 100 * (interval[1] - interval[0]) / (2 * _Z)


def _change_on(
    readings: CampaignReadings,
    bundle: AnalysisContextBundle,
    label: str,
    key: str,
    memo: _Floors,
    way: Literal["known", "at_worst", "at_best"],
) -> tuple[float, float] | None:
    """A candidate's change against the control on an aspect in points, the row's own, and its standard error over
    the per-case shares the row reads; None where it has no row there or too few cases to read one, and where either
    of the two answered nothing there (:func:`_answered_nothing`): its raises, stored as misses, are no change.

    :param way: How the trials whose pass is unknown are read: left out, or as
        :class:`~threetears.evals.analysis.bundle.schema.UnknownPasses` holds them.
    """
    row = next((row for row in readings.on_aspect(label) if row.arm == key), None)
    if row is None or readings.control is None:
        return None
    if any(
        _answered_nothing(bundle, board) for board in bundle.scoreboard if board.variant_key in (key, readings.control)
    ):
        return None
    rate = memo.pass_rate(bundle, readings.control, key)
    if rate is None or rate.samples is None:
        return None
    if way != "known" and rate.unknown is not None:
        control, arm = getattr(rate.unknown, way)
        error = _difference_error(control, arm, paired=rate.unknown.paired)
        return None if error is None else (100 * (fmean(arm) - fmean(control)), 100 * error)
    error = _difference_error(*rate.samples, paired=rate.paired)
    return None if error is None else (row.change, 100 * error)


def _difference_error(first: Sequence[float], second: Sequence[float], *, paired: bool) -> float | None:
    """The standard error of ``mean(second) − mean(first)``: over the per-case differences where paired, else
    Welch's; None below two values on a side."""
    if len(first) < 2 or len(second) < 2:
        return None
    if paired and len(first) == len(second):
        differences = [b - a for a, b in zip(first, second, strict=True)]
        return math.sqrt(variance(differences) / len(differences))
    return math.sqrt(variance(first) / len(first) + variance(second) / len(second))


def _cost_on(bundle: AnalysisContextBundle, key: str) -> tuple[float, float] | None:
    """What a reply costs an arm on an aspect, its scoreboard's cost per reply, and the standard error of its one
    cell's cost per reply; None where it went unpriced, or ran under several test setups there, or none, and where the
    cells keep the arm apart on a coordinate of its identity (:func:`~threetears.evals.analysis.cells.unread_arms`):
    its cost pools two models' or two definitions' replies."""
    board = _board(bundle, key)
    if board is None or unread_arms(bundle.cells, key) or board.reply_cost_usd is None:
        return None
    errors = [
        summary.sem
        for cell in bundle.cell_measures
        if cell.variant_key == key
        for summary in cell.measures.measures
        if summary.name == FLOOR_COST_MEASURE
    ]
    if len(errors) != 1 or errors[0] is None:
        return None
    return board.reply_cost_usd, errors[0]


def _cost_sides(
    bundles: Mapping[str, AnalysisContextBundle], key: str, control: str | None, *, below: bool
) -> list[str]:
    """The aspects where a candidate's cost per reply is below (or above) the control's, both priced there; none where
    either was answered by more than one model there, so its cost per reply pools theirs
    (:func:`~threetears.evals.analysis.cells.split_arms`)."""
    sides = []
    for label, bundle in bundles.items():
        split = split_arms(bundle.cells)
        if any("served_model" in split.get(arm, {}) for arm in (key, control or "")):
            continue
        ours, theirs = _board(bundle, control or ""), _board(bundle, key)
        if ours is None or theirs is None or ours.reply_cost_usd is None or theirs.reply_cost_usd is None:
            continue
        if (theirs.reply_cost_usd < ours.reply_cost_usd) if below else (theirs.reply_cost_usd > ours.reply_cost_usd):
            sides.append(label)
    return sides
