"""Multiple comparisons and guardrails: each contrast tested against the control in the aspect's family, corrected together.

:func:`multiple_comparisons` builds the aspect's family, tests every contrast (:func:`_compare`), corrects the
family by Holm's method (:func:`_corrected_family`) and decides every guardrail (:func:`_guardrail_check`).
:func:`planning_readings` and :func:`reading_scope` read the same families for planning and exploratory labels.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Hashable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import cache, partial
from itertools import batched
from typing import TYPE_CHECKING, Literal, NamedTuple

from threetears.evals.kernel.claims.readings import claim_instruments, describe_judged_reading
from threetears.evals.kernel.unit_rubric import unit_dim_instruments
from threetears.evals.analysis.contention import withhold_contended_latency
from threetears.evals.kernel.numbers import format_number
from threetears.evals.kernel.run_pages import RUN_RESULTS_PAGE
from threetears.evals.analysis.reporting import (
    METRIC_SCORE,
    ScoreRecord,
    project_score_records,
)
from threetears.evals.analysis.stats import (
    ADVICE_BARS,
    CasesRead,
    DECLARED_DIRECTION_SHARE,
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    DirectionBet,
    GuardrailVerdict,
    advice_path,
    bet_decided_at,
    bet_evidence,
    bet_reached,
    bounded_difference_interval,
    bounded_mean_p,
    bounded_separation_p,
    cases_short,
    cases_worse,
    composite_significance,
    contrast_cases,
    contrast_samples,
    covering_interval,
    difference_interval,
    direction_bet,
    equivalence_untested_reason,
    exact_decimal,
    GUARDRAIL_HELD_NEEDS_RANGE,
    guardrail_decision,
    guardrail_whichever_way,
    ReadingCounts,
    unread_samples,
    holm_adjust,
    interval_clears,
    INTERVAL_ROUNDING,
    interval_holds,
    interval_permits_separation,
    no_spread_p,
    paired_equivalence,
    pairing_correlation,
    SeparationTest as SeparationReading,
    separation_test,
    unseen_share,
)
from threetears.evals.kernel.campaign import ReadingKind
from threetears.evals.schema.reading_states import StateOf
from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.analysis.style import (
    AFTER_THE_RESULTS,
    ADDITIONS_UNTIMED,
    COUNTED_SINCE,
    LATE_COMPARISON,
    UNDO_LOWERING_IGNORED_SENTENCE,
    cases_unread_said,
    lost_trials_said,
    quick_waits_on_said,
    unfinished_said,
    unknown_passes_said,
    unread_trials_said,
)
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.luck import gap_way, luck_misled, luck_p
from threetears.evals.analysis.shown import (
    Alone,
    Call,
    HeldBack,
    LostTrials,
    Row,
    SideTrials,
    by_its_own_test,
    by_sign_flip,
    call_rows,
    flip_interval,
    lost_trials,
    step_edge,
    tuned_edge,
)
from threetears.evals.analysis.significance import (
    SeparationTest,
    look_parts,
    look_sizes,
    looks_alpha,
    looks_confidence,
    looks_taken,
    read_share,
)
from threetears.evals.kernel.declaration import (
    JUDGED_MERIT_AXIS,
    AspectDesign,
    MembershipChange,
    axis_in_question_scope,
    family_measure,
)
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.metrics import (
    MEASURING_SPEND_MEASURES,
    ACCURACY_MEASURE,
    MATCH_MEASURE,
    MeritAxis,
    MetricDescriptor,
    classifier_label_of,
    describe_reported_measure,
    goal_check_measure,
    is_latency_measure,
    materiality,
    reads_as_rate,
    reads_turns,
    summary_population,
)
from threetears.evals.kernel.result_reading import ResultView, rejudge_records
from threetears.evals.kernel.result_condition import (
    ResultOutcome,
    candidate_failure_cause,
    classify_result,
    runs_again,
)
from threetears.evals.kernel.scoring import PassStandard, capability_scores
from threetears.evals.schema.models import RubricScale
from threetears.evals.kernel.surface import (
    GuardrailCell,
    GuardrailCheck,
    GuardrailCount,
    GuardrailDecision,
    GuardrailReadings,
)
from threetears.evals.analysis.bundle.schema import (
    TRIAL_PASS_NAME,
    ArmCases,
    ComparedCell,
    ComparisonFamily,
    ComparisonReading,
    ComparisonVerdict,
    FLOOR_COST_MEASURE,
    FamilyComparison,
    DescriptiveContrast,
    FloorContrast,
    PairingCorrelation,
    JudgedMeasure,
    MultipleComparisons,
    ReadingScope,
    RealizedDesign,
    UnknownPasses,
    late_criteria,
    asks_a_question,
    question_axes,
)
from threetears.evals.analysis.bundle.measures import (
    answered_unclassified,
    as_miss,
    classifies,
    grades_otherwise,
    measures_walked_once,
    pool_measures,
    pooled_means,
    pooled_rates,
    pooled_total,
    miss_counts,
)
from threetears.evals.analysis.bundle.mechanisms import (
    MechanismObservations,
    model_contrast_confounds,
    served_model_confounds,
    ServedModels,
)
from threetears.evals.analysis.bundle.counted import VersionRun, ordered
from threetears.evals.analysis.bundle.deciding import UNASKED_QUICK_SENTENCE, DecidedOn, unasked_disclosure
from threetears.evals.analysis.bundle.trials import RedrawnCells, listed_readings, read_trial
from threetears.evals.analysis.bundle.cell_reads import (
    boundary_dimensions,
    CellKey,
    judged_values,
    non_faulted,
    took_no_turn,
    projected_readings,
    unread_by_case,
    failed_by_case,
    lost_by_reading,
)

if TYPE_CHECKING:  # runtime models — TYPE_CHECKING-only to keep the runtime import graph minimal.
    from threetears.evals.kernel.result_reading import ResultView
    from threetears.evals.schema.models import EvalRun


#: Why a bundle carries no family of comparisons, one sentence per cause.
#: Opens an aspect's leads: every reading beside the ones it is decided on (:func:`_lead_family`).
_LEADS = (
    "These readings are leads, which this aspect is not decided on. Each keeps its own figures and its own "
    "luck; none is corrected with another or called better or worse, so a difference among them is one for a later "
    "question to ask."
)
#: Why there is no control to compare with, and what then goes undone (:func:`_no_control`): none is named, or the one named
#: has nothing to read here.
_NO_CONTROL = "No version is named the control, so {undone}."
_NO_CONTROL_READ = "The version named the control has no results here, so {undone}."
#: What goes unchecked of a guardrail then.
_NO_GUARDRAIL = "no guardrail was checked, which is not the same as held"
#: Where a campaign that names no control compares its versions.
_READ_IN_PAIRS = "The versions are compared with each other in the scorecard, under By aspect, pair by pair."


def _no_control(realized: RealizedDesign, *, paired: bool) -> str:
    """Why an aspect holds no contrast against a control.

    :param realized: The derived design, which found none.
    :param paired: Whether its versions are compared two by two: several have results on it, and something it grades can
        fail a trial, since a pair is read on the pass rate alone.
    :return: The sentences, which say where several versions are compared all the same.
    """
    if realized.control_excluded is not None:
        return _NO_CONTROL_READ.format(undone="nothing is compared with it")
    said = _NO_CONTROL.format(undone="nothing is compared with one here")
    return f"{said} {_READ_IN_PAIRS}" if paired else said


def _no_guardrail(realized: RealizedDesign) -> str:
    """Why no guardrail was checked on an aspect that has one and found no control.

    :param realized: The derived design, which found none.
    :return: The sentence.
    """
    return (_NO_CONTROL if realized.control_excluded is None else _NO_CONTROL_READ).format(undone=_NO_GUARDRAIL)


#: Each reading's figure per case: its value, or how many observations that value is the mean of.
type _PerCase[T: (int, float)] = dict[tuple[ReadingKind, str], dict[str, T]]


def _per_case_values(
    members: list[ResultView], judged_rows: dict[str, list[ScoreRecord]], *, profile: HostProfile
) -> _PerCase[float]:
    """Every reading's per-case values alone (:func:`_per_case`), for a caller that reads one result at a time."""
    return _per_case(members, judged_rows, profile=profile)[0]


def _per_case(
    members: list[ResultView],
    judged_rows: dict[str, list[ScoreRecord]],
    *,
    profile: HostProfile,
    totalled: Collection[tuple[ReadingKind, str]] = (),
) -> tuple[_PerCase[float], _PerCase[int], _PerCase[float]]:
    """Every numeric or boolean reading of one cell, as one value per case — the unit a family comparison tests.

    A case is the independent draw (rule: count cases, not attempts), so repeats of one case are
    averaged before any test sees them. A measure's per-case value is read off the same walk the
    cell's own collection is (:func:`pool_measures`, each measure over its own population), so the value tested and
    the value the cell reports are one computation: a numeric measure's is the summary's mean (:func:`pooled_means`),
    a boolean's the summary's rate, a share on 0 to 1 (:func:`pooled_rates`). A judged dimension's is read off the
    non-faulted results' scores, as :func:`_bar_reading` reads one. A text or categorical measure has none.

    :param members: One cell's results, faulted ones included.
    :param judged_rows: Projected judged-score rows by result id.
    :param profile: The host whose vocabulary this reads.
    :param totalled: The readings whose observations are added up too, for a caller that reads a trial with none at the
        ends of its scale beside them (:class:`ReadingCounts`).
    :return: ``{(reading, name): {test_case_id: per-case value}}`` for every reading with a per-case value; the
        same with how many observations each value is the mean of: a reading taken on some trials alone is a mean of
        fewer than its case ran, and two arms' values over different counts do not vary alike; and, for ``totalled``
        alone, what those observations add up to.
    """
    by_case: dict[str, list[ResultView]] = defaultdict(list)
    for result in members:
        by_case[result.test_case_id].append(result)
    values: _PerCase[float] = defaultdict(dict)
    observed: _PerCase[int] = defaultdict(dict)
    totals: _PerCase[float] = defaultdict(dict)
    for case_id in sorted(by_case):
        # The candidate's own spend among them (``production_replicating_cost``, which the walk yields over the
        # turns the candidate took and only where a result measured it): a contrast on cost tests it, never
        # ``cost_usd``, which sums the judge's spend too.
        # Each summary's mean, in the collection's name order, with no summary built (:func:`pooled_means`).
        pooled = pool_measures(by_case[case_id], profile=profile, undeclared="scored")
        for name, mean in pooled_means(pooled).items():
            values[("measure", name)][case_id] = mean
        # A boolean's per-case value is its rate, the share of the case's observations held True: the cell's own
        # ``rate`` over that case alone (:func:`pooled_rates`), as the pass rate is a case's share of trials passed.
        for name, rate in pooled_rates(pooled).items():
            values[("measure", name)][case_id] = rate
        for name, (_descriptor, observations, _cases) in pooled.pooled.items():
            observed[("measure", name)][case_id] = len(observations)
            if ("measure", name) in totalled and case_id in values[("measure", name)]:
                totals[("measure", name)][case_id] = pooled_total(pooled, name)
    scores: dict[tuple[str, str], list[float]] = defaultdict(list)
    for result in non_faulted(members):
        for dimension, record in judged_values(judged_rows.get(result.id, [])):
            if record.value is not None:
                scores[(dimension, result.test_case_id)].append(float(record.value))
    for (dimension, case_id), case_scores in sorted(scores.items()):
        values[("judged", dimension)][case_id] = sum(case_scores) / len(case_scores)
        observed[("judged", dimension)][case_id] = len(case_scores)
        if ("judged", dimension) in totalled:
            totals[("judged", dimension)][case_id] = sum(case_scores)
    return values, observed, totals


class PlanningReading(NamedTuple):
    """One reading a comparison family could test, as earlier runs observed it: every repeat, by run and case."""

    reading: ReadingKind
    name: str
    higher_is_better: bool
    #: The reading's declared inclusive bounds, or None where it declares none.
    value_range: tuple[float, float] | None
    #: ``{run id: {test case id: [one value per repeat]}}``, in run and case order.
    repeats: dict[str, dict[str, list[float]]]


class _KeptResult(NamedTuple):
    """What :func:`planning_readings` keeps of one result once it is read: its values, not the result."""

    #: Where it sits among its run's results: its case, ``k`` and id.
    order: tuple[str, int, str]
    #: Its per-case value of each reading (:func:`_per_case_values`).
    values: dict[tuple[ReadingKind, str], dict[str, float]]
    #: Its values read as a miss, when it is a failure that landed no verdict; which of the two counts turns on every
    #: run's verdicts, known only once all are read (:func:`miss_counts`).
    as_miss: dict[tuple[ReadingKind, str], dict[str, float]] | None


class _RunRepeats(NamedTuple):
    """What :func:`planning_readings` keeps of one run once its results are read."""

    #: The cases the run answered without failing and without landing a verdict (:func:`grades_otherwise`).
    answered_unclassified: set[str]
    kept: list[_KeptResult]


def planning_readings(
    runs: list[EvalRun], results: Iterable[ResultView], *, profile: HostProfile
) -> list[PlanningReading]:
    """Every reading an unscoped comparison family would test, with each earlier run's per-repeat values.

    What a power pre-flight plans from: the readings :func:`_family_readings` admits for a question that names
    no axis (a measure with a better end on a merit axis, a capability judged dimension), each observation
    read by the one walk a family's per-case value is read by (:func:`_per_case_values`, over the one result),
    so a repeat's value here and a case's mean in a comparison are one computation. Guardrails are left out:
    they are held, not tested for a difference; so is latency read under concurrency, which no comparison reads.

    **Each result is read down to its values before the next page is read.** A template's history is every result of
    every run of it, so nothing here holds more than a page of results and the values read so far: ``results`` is
    read once, lazily (a walk of the runs' readings,
    :meth:`~threetears.evals.kernel.storage.EvalStorage.iter_result_readings`), a page at a time, and each page's
    results are read run by run. The runs' results may come in any order across runs; within a run, in the store's
    order. What reads across runs (a failure that landed no verdict counts as a miss on a case another run classified,
    :func:`failures_as_misses`; a dimension any result scored as a boundary is a guardrail; the scale a dimension was
    answered on, the last run in ``runs`` order to answer it deciding) is kept as the few facts it needs and applied
    once every run is read, so the readings are the ones every run's results read at once give. A run none of
    ``results`` belongs to is read as no earlier run: nothing of it, its launch scales included, is planned from.

    :param runs: The earlier runs.
    :param results: Their results, each read once: in any order across runs, and in the store's order within one.
    :param profile: The host whose vocabulary this reads.
    :return: One entry per reading with a value, sorted by reading kind and name.
    :raises ValueError: A result belongs to none of ``runs``.
    """
    listed = {run.id: run for run in runs}
    # The scale each template dim was answered on, as each run's scores carried it: laid, in ``runs`` order, over what
    # each run recorded at launch once every run is read.
    answered_scales: dict[str, dict[str, RubricScale]] = {}
    # Each claim reading's criterion, as its rows carry it: a claim reading is described as one, never on a scale.
    claim_rows: list[tuple[str, str]] = []
    # Each unit reading's unit dimension, likewise: a rate of units, never a level on a scale.
    unit_rows: list[tuple[str, str]] = []
    classified_cases: set[str] = set()
    boundary: set[str] = set()
    kept: dict[str, _RunRepeats] = {}
    for page in batched(results, RUN_RESULTS_PAGE):
        page_runs: dict[str, list[ResultView]] = {}
        for result in page:
            page_runs.setdefault(result.eval_run_id, []).append(result)
        for run_id, members in page_runs.items():
            run = listed.get(run_id)
            if run is None:
                raise ValueError(f"the planning read handed out a result of run {run_id!r}, none of the runs it read")
            run_repeats = kept.setdefault(run_id, _RunRepeats(answered_unclassified=set(), kept=[]))
            run_scales = answered_scales.setdefault(run_id, {})
            for result in members:
                if classifies(result):
                    classified_cases.add(result.test_case_id)
                if answered_unclassified(result):
                    run_repeats.answered_unclassified.add(result.test_case_id)
            boundary |= boundary_dimensions(members)
            # Latency read under concurrency is in no comparison (#701), so it plans none either.
            read = withhold_contended_latency(members, profile.measures)
            as_misses = [miss for miss in map(as_miss, members) if miss is not None]
            misses = {result.id: result for result in withhold_contended_latency(as_misses, profile.measures)}
            # A judged score is read off the judge's scores, which a verdict read as a miss leaves as they were.
            projection = project_score_records([run], read, known_run_ids=None, archived_run_ids=None, profile=profile)
            judged_rows: dict[str, list[ScoreRecord]] = {}
            for record in projection.records:
                judged_rows.setdefault(record.result_id, []).append(record)
                if record.metric == METRIC_SCORE and record.rubric_dim and record.rubric_scale is not None:
                    run_scales[record.rubric_dim] = record.rubric_scale
                if record.instrument is not None and record.rubric_dim:
                    claim_rows.append((record.rubric_dim, record.instrument))
                if record.unit_dim is not None and record.rubric_dim:
                    unit_rows.append((record.rubric_dim, record.unit_dim))
            # One memo per page, not per read: it holds each walked result, so a read-long memo would hold the history
            # the page-at-a-time walk exists not to hold. Within the page, each name is described once.
            with measures_walked_once():
                for result in read:
                    miss = misses.get(result.id)
                    run_repeats.kept.append(
                        _KeptResult(
                            order=(result.test_case_id, result.k_iteration, result.id),
                            values=_per_case_values([result], judged_rows, profile=profile),
                            as_miss=(
                                _per_case_values([miss], judged_rows, profile=profile) if miss is not None else None
                            ),
                        )
                    )
    read_runs = [run for run in runs if run.id in kept]
    scales: dict[str, RubricScale] = {dim: scale for run in read_runs for dim, scale in run.rubric_scales.items()}
    for run in read_runs:
        scales.update(answered_scales[run.id])
    repeats: dict[tuple[ReadingKind, str], dict[str, dict[str, list[float]]]] = {}
    for run in read_runs:
        run_repeats = kept[run.id]
        grading_otherwise = grades_otherwise(run_repeats.answered_unclassified, classified_cases)
        for kept_result in sorted(run_repeats.kept, key=lambda one: one.order):
            values = kept_result.values
            if kept_result.as_miss is not None and miss_counts(
                kept_result.order[0], classified_cases, grading_otherwise=grading_otherwise
            ):
                values = kept_result.as_miss
            for reading, by_case in values.items():
                for case_id, value in by_case.items():
                    repeats.setdefault(reading, {}).setdefault(run.id, {}).setdefault(case_id, []).append(value)
    instruments = claim_instruments(claim_rows)
    unit_dims = unit_dim_instruments(unit_rows)
    readings = []
    for (kind, name), by_run in sorted(repeats.items()):
        if kind == "measure":
            descriptor = describe_reported_measure(name, profile.measures)
            if (
                descriptor.higher_is_better is None
                or classifier_label_of(name) is not None
                or not axis_in_question_scope(descriptor.merit_axis, [])
            ):
                continue
            higher, value_range = descriptor.higher_is_better, _measure_range(descriptor)
        else:
            if name in boundary:
                continue
            judged = describe_judged_reading(
                name, scales=scales, instruments=instruments, measures=profile.measures, unit_dims=unit_dims
            )
            if judged.higher_is_better is None:
                continue
            higher, value_range = judged.higher_is_better, judged.value_range
        readings.append(PlanningReading(kind, name, higher, value_range, by_run))
    return readings


def _family_readings(
    axes: list[MeritAxis], catalog: dict[str, MetricDescriptor], measures_judged: list[JudgedMeasure]
) -> dict[tuple[ComparisonReading, str], bool]:
    """The readings a question with these axes could draw a verdict from, each with its better direction.

    A measure qualifies when it has a better end (a reading with none cannot improve or regress) and
    sits on one of the axes. A boolean one is tested on its rate per case, the share of a case's observations held
    True, as the pass rate is tested on a case's share of trials passed; a text or categorical one has no value with
    an order to test, whatever it declares, so it is in no family. A per-label classifier statistic does not qualify
    either, because it is computed from a whole cell's confusion counts and has no per-case value to test. A
    capability judged dimension sits on the quality axis. A guardrail — a boundary judged dimension, or a measure declared one, which serves no
    axis — is in no family: it is held, never traded against a gain, and is decided on its own
    (:func:`_guardrails`). An unscoped question (no axes) asks about every axis — every axis, not every measure:
    a measure that serves no merit axis contributes to no verdict (:data:`MeritAxis`), scoped or not
    (:func:`~threetears.evals.kernel.declaration.axis_in_question_scope`).
    That is how the measuring apparatus's own readings stay out of a contrast between candidates: the
    judge phase's time (``judge_ms``), the drain wait, and ``cost_usd`` and ``program_cost``, which sum the
    judge's spend — what it cost to MEASURE an arm. The candidate's spend is ``production_replicating_cost``,
    on the cost axis.

    :param axes: The question's merit axes; empty for an unscoped question.
    :param catalog: The bundle's measure catalog.
    :param measures_judged: The bundle's judged measures.
    :return: ``{(reading, name): higher_is_better}``.
    """
    readings: dict[tuple[ComparisonReading, str], bool] = {}
    for name, descriptor in catalog.items():
        # The rule the declaration gate offers primary readings by, so the two cannot disagree.
        if family_measure(name, descriptor, axes) and descriptor.higher_is_better is not None:
            readings[("measure", name)] = descriptor.higher_is_better
    if axis_in_question_scope(JUDGED_MERIT_AXIS, axes):
        for measure in measures_judged:
            # A withheld claim reading (its arms lost cells at shares that differ) ranks nothing, so it is in no family.
            if measure.axis == "capability" and measure.withheld is None:
                readings[("judged", measure.name)] = measure.higher_is_better
    return readings


def described_measures(catalog: Mapping[str, MetricDescriptor]) -> list[str]:
    """The measures no family or guardrail can hold because neither end of them is better, by key: a number or a yes or
    no per result, never a text, a category or a per-label statistic, which have no value per case to compare."""
    return sorted(
        name
        for name, descriptor in catalog.items()
        if descriptor.higher_is_better is None
        and descriptor.data_type not in ("text", "categorical")
        and classifier_label_of(name) is None
        and name not in MEASURING_SPEND_MEASURES
    )


def _descriptive_contrast(
    name: str,
    control: tuple[CellKey, dict[str, float]],
    contrast: tuple[CellKey, dict[str, float]],
    *,
    observed: tuple[Mapping[str, int], Mapping[str, int]],
) -> DescriptiveContrast:
    """One arm against the control on a measure with no better end, its samples as a comparison's are
    (:func:`_test_samples`)."""
    a, b, paired = _test_samples(control[1], contrast[1])
    return DescriptiveContrast(
        name=name,
        control=_compared_cell(control, a),
        contrast=_compared_cell(contrast, b),
        test="paired" if paired else "unpaired",
        case_values=(list(a), list(b)),
        case_observations=_observations(control[1], contrast[1], observed),
    )


def _compared_cell(side: tuple[CellKey, dict[str, float]], sample: Sequence[float]) -> ComparedCell:
    """One side of a contrast whose sample is some of its cases' values."""
    (variant_key, apparatus_class_id), values = side
    return ComparedCell(
        variant_key=variant_key,
        apparatus_class_id=apparatus_class_id,
        n_cases=len(sample),
        mean=sum(sample) / len(sample),
        n_left_out=len(values) - len(sample),
    )


#: The overall pass rate's range: a share of a case's usable trials.
_TRIAL_PASS_RANGE = (0.0, 1.0)


def _is_rate(
    reading: tuple[ComparisonReading, str],
    catalog: Mapping[str, MetricDescriptor],
    judged_ranges: Mapping[str, tuple[float, float]],
) -> bool:
    """Whether a family reading is a rate (:func:`~threetears.evals.kernel.metrics.reads_as_rate`), by the bundle's
    measure catalog and its judged dimensions' scales."""
    kind, name = reading
    return reads_as_rate(kind, name, descriptor=catalog.get(name), value_range=judged_ranges.get(name))


def _measure_range(descriptor: MetricDescriptor) -> tuple[float, float] | None:
    """The range a measure's per-case values lie on: a boolean's is its rate's, a share on 0 to 1 as the pass rate's
    is, whatever it declares; any other measure's is its declared range, or None where it declares none."""
    return _TRIAL_PASS_RANGE if descriptor.data_type == "boolean" else descriptor.value_range


def reading_range(
    reading: tuple[ComparisonReading, str],
    catalog: Mapping[str, MetricDescriptor],
    measures_judged: Iterable[JudgedMeasure],
) -> tuple[float, float] | None:
    """The range a family reading's per-case values lie on: a measure's (:func:`_measure_range`), a judged dimension's
    scale, or the pass rate's 0 to 1; None where it declares none.

    :param reading: The reading's kind and name.
    :param catalog: The bundle's measure catalog.
    :param measures_judged: The bundle's judged measures.
    :return: Its inclusive bounds, or None.
    """
    kind, name = reading
    if kind == "trial":
        return _TRIAL_PASS_RANGE
    if kind == "measure":
        return _measure_range(catalog[name])
    return next((judged.value_range for judged in measures_judged if judged.name == name), None)


def unread_ends(
    reading: tuple[ComparisonReading, str],
    catalog: Mapping[str, MetricDescriptor],
    measures_judged: Iterable[JudgedMeasure],
) -> tuple[float, float] | None:
    """What a trial a reading was not read on counts as at its worst and at its best: the two ends of the range its values
    lie on (:func:`reading_range`), the better one last. None where it declares no range, so nothing bounds what the
    trial would have read, or no better end, so no claim is made of it.

    :param reading: The reading's kind and name.
    :param catalog: The bundle's measure catalog.
    :param measures_judged: The bundle's judged measures.
    :return: ``(worst, best)``, or None.
    """
    kind, name = reading
    ends = reading_range(reading, catalog, measures_judged)
    if kind == "trial" or ends is None:
        return ends
    higher = (
        catalog[name].higher_is_better
        if kind == "measure"
        else next((judged.higher_is_better for judged in measures_judged if judged.name == name), None)
    )
    return None if higher is None else ends if higher else (ends[1], ends[0])


def unknown_passes_of(control: ReadingCounts, contrast: ReadingCounts) -> UnknownPasses | None:
    """The unread trials of a contrast, and its samples with every one of them at each end; None where there is none
    among the trials the two samples read."""
    ends = unread_samples(control, contrast)
    if ends is None:
        return None
    (worst_a, worst_b, paired), (best_a, best_b, _) = ends
    cases_a, cases_b, _ = contrast_cases(control.shares(unknown=True), contrast.shares(unknown=True))
    return UnknownPasses(
        control=sum(control.unknown.values()),
        contrast=sum(contrast.unknown.values()),
        control_ran=control.ran,
        contrast_ran=contrast.ran,
        paired=paired,
        at_worst=(worst_a, worst_b),
        at_best=(best_a, best_b),
        case_trials=([control.trials(case) for case in cases_a], [contrast.trials(case) for case in cases_b]),
    )


def _read_both_ways(
    one: _Tested,
    counts: tuple[ReadingCounts, ReadingCounts] | None,
    keys: tuple[CellKey, CellKey],
    compare: Callable[[tuple[CellKey, dict[str, float]], tuple[CellKey, dict[str, float]]], _Tested],
) -> _Tested:
    """A comparison with the two readings its unread trials leave open beside it: every one of the arm's at the reading's
    worst and the control's at its best, and the reverse. As given where every trial was read, or no test ran.

    :param one: The comparison over the graded trials.
    :param counts: The control's trials on the reading and the arm's; None where every one was read.
    :param keys: The control's cell and the arm's.
    :param compare: The same test, over a cell and its per-case values for the control and for the arm.
    """
    if counts is None or one.p_raw is None:
        return one
    control, contrast = counts
    ours, theirs = keys
    unknown = unknown_passes_of(control, contrast)
    if unknown is None:
        return one
    return one._replace(
        comparison=one.comparison.model_copy(update={"unknown_passes": unknown}),
        both_ways=(
            compare((ours, control.shares(unknown=True)), (theirs, contrast.shares(unknown=False))),
            compare((ours, control.shares(unknown=False)), (theirs, contrast.shares(unknown=True))),
        ),
    )


def _less_what_failed(one: _Tested, pair: tuple[_CellReads, _CellReads]) -> _Tested:
    """A comparison on a measure that declares no range, with the trials it leaves out counted, and claiming nothing where
    the side its difference favours failed some of them.

    On a declared range such a trial is read at both ends (:func:`_read_both_ways`). With none, nothing bounds what it
    would have read, so a version that fails on the cases it would have got wrong would lead on the ones it answered.
    The p is then 1, there is no interval (:func:`_drawn`), and the reason names the remedy. A difference against the side
    that failed stands: failing cannot have flattered the other. So does one beside trials that went unread some other
    way.

    :param one: The comparison over the trials read, uncorrected.
    :param pair: What the control's cell and the arm's read.
    """
    comparison = one.comparison
    reading = comparison.reading, comparison.name
    left_out = _left_out_on(reading, pair)
    failed = tuple(side.failed_left_out.get(reading, 0) for side in pair)
    comparison = comparison.model_copy(update={"unread_left_out": left_out})
    if not comparison.delta or not failed[(comparison.delta > 0) == comparison.higher_is_better]:
        return one._replace(comparison=comparison)
    sides = {
        side: cell.model_copy(update={"n_failed_left_out": count, "n_ran": read.passes.ran})
        for side, cell, count, read in zip(
            ("control", "contrast"), (comparison.control, comparison.contrast), failed, pair, strict=True
        )
    }
    if comparison.verdict == "untested":
        return one._replace(comparison=comparison.model_copy(update=sides))
    p_raw = None if one.p_raw is None else 1.0
    reason = unread_trials_said(0, sum(left_out or ()), sum(failed))
    update = {**sides, "p_raw": p_raw, "not_separated_reason": reason}
    return one._replace(p_raw=p_raw, comparison=comparison.model_copy(update=update))


def _trial_pass_counts(members: list[ResultView], standard: PassStandard) -> ReadingCounts:
    """One cell's overall pass rate per case, as counts: each case's usable trials passed and its usable trials, the
    case's share passed being the one over the other, and its trials whose pass is unknown.

    Each trial ends as the scoreboard reads it (:func:`~threetears.evals.analysis.bundle.trials.read_trial`), so a
    case's value and the census are one classification. A lost trial says nothing about the candidate and is in no
    case's share, as it is in no arm's usable count; a case that lost every trial has no value. Repeats of a case are
    averaged before any test sees them, as every other reading's are (:func:`_per_case_values`): the case is the
    independent draw. A cell none of whose usable trials carried a pass criterion has no pass rate to compare: each
    of its trials passed only because nothing could fail it.

    :param members: One cell's results.
    :param standard: What the aspect holds a trial to, as the scoreboard is given it.
    :return: The counts, over the cases with a usable trial or one whose pass is unknown.
    """
    by_case: dict[str, list[bool]] = defaultdict(list)
    unknown: dict[str, int] = defaultdict(int)
    graded = False
    for result in members:
        reading = read_trial(result, standard)
        if reading.state != "lost":
            by_case[result.test_case_id].append(reading.state == "passed")
            graded = graded or not reading.no_criterion
        elif reading.unknown:
            unknown[result.test_case_id] += 1
    if not graded:
        return ReadingCounts({}, {}, len(members))
    return ReadingCounts(
        {case_id: (sum(passed), len(passed)) for case_id, passed in sorted(by_case.items())},
        dict(sorted(unknown.items())),
        len(members),
    )


def _test_samples(
    control_values: Mapping[str, float], contrast_values: Mapping[str, float]
) -> tuple[list[float], list[float], bool]:
    """The two samples a contrast against the control reads, and whether they are paired.

    Paired over the cases both cells ran when they share at least two — far more powerful, and the design
    a fixed case set exists for — else each side's per-case values, unpaired. One choice for every reading
    of a contrast, a comparison's and a guardrail's alike.

    :return: ``(control sample, contrast sample, paired)``, the two aligned by case when paired
        (:func:`~threetears.evals.analysis.stats.contrast_samples`, the rule the frontier's boundary pillar reads too).
    """
    return contrast_samples(control_values, contrast_values)


def _observations(
    control_values: Mapping[str, float],
    contrast_values: Mapping[str, float],
    observed: tuple[Mapping[str, int], Mapping[str, int]] | None,
) -> tuple[list[int], list[int]] | None:
    """How many observations each value of the two samples (:func:`_test_samples`) is the mean of, aligned with them;
    None where they were not counted for some case the samples read."""
    if observed is None:
        return None
    cases_a, cases_b, _ = contrast_cases(control_values, contrast_values)
    if not (set(cases_a) <= set(observed[0]) and set(cases_b) <= set(observed[1])):
        return None
    return [observed[0][case] for case in cases_a], [observed[1][case] for case in cases_b]


class _Tested(NamedTuple):
    """One comparison before its family's correction: the comparison, the p's it carries, and its samples."""

    comparison: FamilyComparison
    p_raw: float | None
    equivalence_p_raw: float | None
    samples: tuple[list[float], list[float]]
    #: The reading's declared range, which bounds the interval on its delta (:func:`difference_interval`).
    value_range: tuple[float, float] | None = None
    #: Whether the reading is a rate (:func:`_is_rate`), whose contrast is drawn on the bounded interval.
    rate: bool = False
    #: The paired samples in the order the cases were added, where the mixture bet read the comparison (a quick-path
    #: comparison's, paired, on a declared range): its p and its interval are that bet's.
    bet_samples: tuple[list[float], list[float]] | None = None
    #: Why no test ran, in the shared reading states' closed set of reasons, where none ran; a family decided on its
    #: primary states it on a primary it cannot decide.
    untested_state: StateOf | None = None
    #: Whether the p is the engine's bounded test on 0 to 1 (:func:`_fixed_count_test`), which its family re-reads with
    #: its stakes tuned to the level each interval is read at.
    tuned: bool = False
    #: Whether every value is a case's share of trials that passed, on the same cases both sides, so a campaign's deciding
    #: row reads it by the paired sign-flip (:mod:`~threetears.evals.analysis.shown`).
    yes_no: bool = False
    #: What the bet on which way each case falls holds, where it reads the comparison (:func:`_by_direction`): its p, its
    #: evidence and its interval are then that bet's, and a claim of no worse than a margin stays the mixture bet's.
    direction: DirectionBet | None = None
    #: Each side's trials on a yes/no reading as counts, those the setup lost among them; None on any other.
    sides: tuple[SideTrials, SideTrials] | None = None
    #: On the pass, where some trial's pass is unknown: the same comparison with every such trial of the arm failed and
    #: of the control passed, and the reverse. A claim of direction stands only where it holds in all three.
    both_ways: tuple[_Tested, _Tested] | None = None

    @property
    def readings(self) -> tuple[_Tested, ...]:
        """This comparison, and each reading its unknown trials leave open."""
        return (self, *(self.both_ways or ()))

    def lost(self, *, margin: float | None = None) -> LostTrials | None:
        """What the trials the setup lost leave open of its gap, or, with a ``margin``, of the claim that the arm is no worse
        than that (:func:`~threetears.evals.analysis.shown.lost_trials`); None where they leave nothing open."""
        if self.sides is None:
            return None
        return lost_trials(*self.sides, margin=margin, higher_is_better=self.comparison.higher_is_better)


def _side_trials(counts: ReadingCounts) -> SideTrials:
    """A cell's trials on a yes/no reading as counts, those nobody read and those the setup lost apart."""
    read, unread = sum(count for _, count in counts.graded.values()), sum(counts.unknown.values())
    return SideTrials(sum(total for total, _ in counts.graded.values()), read, unread, counts.ran - read - unread)


def _in_every_reading(one: _Tested) -> _Tested:
    """``one`` with the p's that hold with its unknown trials at either end of their scale: the largest over its readings,
    and 1 for a separation where the readings differ in direction, since no one direction is then shown.

    **What the two ends bound.** The bounded and sequential tests only gain from a higher value on the arm's side and a
    lower one on the control's, so no way of filling the unknown trials reads outside their two ends. A t test rests on
    the spread too, and a filling between the ends can spread the cases more than either. On one, holding at both ends
    controls the error rate, and does not bound every filling."""
    if one.both_ways is None:
        return one
    ways = {gap_way(control, contrast) for control, contrast in (reading.samples for reading in one.readings)}
    p_raw = max(1.0 if reading.p_raw is None else reading.p_raw for reading in one.readings) if len(ways) == 1 else 1.0
    equivalence = (
        None
        if one.equivalence_p_raw is None
        else max(1.0 if reading.equivalence_p_raw is None else reading.equivalence_p_raw for reading in one.readings)
    )
    if one.direction is not None:
        # That bet has read its unknown trials at both ends already, after every case.
        comparison = one.comparison.model_copy(update={"equivalence_p_raw": equivalence})
        return one._replace(equivalence_p_raw=equivalence, comparison=comparison)
    update = {"p_raw": p_raw, "equivalence_p_raw": equivalence}
    for side in ("evidence_better", "evidence_worse"):
        held = [getattr(reading.comparison, side) for reading in one.readings]
        update[side] = None if None in held else min(held)
    return one._replace(p_raw=p_raw, equivalence_p_raw=equivalence, comparison=one.comparison.model_copy(update=update))


class _Drawn(NamedTuple):
    """A comparison's intervals at its family's level, each covering every reading its unknown trials leave open.

    :ivar shown: The interval on the difference, by the method the reading is drawn by.
    :ivar bounded: The bounded test's, on the reading's declared range.
    :ivar on_bounded: Whether ``shown`` is ``bounded``.
    """

    shown: tuple[float, float] | None
    bounded: tuple[float, float] | None
    on_bounded: bool


def _drawn(one: _Tested, level: float) -> _Drawn:
    """A comparison's intervals at ``level``.

    A rate is drawn on its bounded interval, the method every reading of a rate is read by, so a reading's interval
    nests inside its contrast's. With no spread no t interval exists, and the bounded test's stands for it too, so a
    separation is never shown with no interval beside it (#597). A bet's reading is drawn on the bet's interval, over
    the cases in the order added: every difference no read so far has ruled out, so it leaves zero out exactly where the
    bet ever reached the level, and stays so. The observed difference can then lie outside it, or none be left, where the
    earlier cases and the later ones show different changes (:func:`_cases_disagree`).
    """
    if one.both_ways is not None:
        drawn = [_drawn(reading._replace(both_ways=None, rate=one.rate), level) for reading in one.readings]
        return _Drawn(
            covering_interval([each.shown for each in drawn]),
            covering_interval([each.bounded for each in drawn]),
            drawn[0].on_bounded,
        )
    comparison = one.comparison
    if comparison.failed_left_out:
        # Nothing bounds the trials its favoured side failed, so nothing bounds the difference either.
        return _Drawn(None, None, False)
    control_sample, contrast_sample = one.samples
    bounded = (
        None
        if one.value_range is None
        else bounded_difference_interval(
            *(one.bet_samples or one.samples),
            paired=one.bet_samples is not None or comparison.test == "paired",
            value_range=one.value_range,
            confidence=level,
            mixture=one.bet_samples is not None,
        )
    )
    on_bounded = one.value_range is not None and (
        one.rate or comparison.basis in ("bounded", "identical") or one.bet_samples is not None
    )
    shown = (
        bounded
        if on_bounded
        else difference_interval(
            control_sample,
            contrast_sample,
            paired=comparison.test == "paired",
            confidence=level,
            value_range=one.value_range,
        )
    )
    return _Drawn(shown, bounded, on_bounded)


def _drawn_by_its_bet(one: _Tested, *, bar: float, level: float, margin_level: float) -> _Drawn:
    """A quick comparison's intervals: the one shown at ``level``, by the bet that reads it (the direction bet's leaves zero
    out exactly where a side's evidence ever reached ``bar``, one over what ``level`` leaves), and the mixture bet's at
    ``margin_level``, which a claim of no worse than a margin reads."""
    drawn = _drawn(one, margin_level)
    if one.direction is not None:
        return drawn._replace(shown=one.direction.interval(bar))
    return drawn if level == margin_level else drawn._replace(shown=_drawn(one, level).shown)


def _by_direction(one: _Tested) -> _Tested:
    """A quick comparison's yes/no reading, read by the bet on which way each case falls
    (:func:`~threetears.evals.analysis.stats.direction_bet`): its evidence each way, its p and its interval are that bet's
    (owner ruling, 2026-12-24: better or worse means more than luck on the cases tested). It leans no way, whatever the
    question asks, and its trials with an unknown pass count against either side.

    As given where the reading is a score, and where the two sides average too different numbers of trials
    (:func:`~threetears.evals.analysis.luck.luck_misled`), which leaves versions that behave alike no longer as likely to
    differ either way: the mixture bet reads those, and is valid there. Either way the read is chosen by how many trials
    ran, never by how they came out.

    :param one: The comparison, tested by the mixture bet over its cases in the order they were added.
    :return: It.
    """
    if not one.yes_no or one.p_raw is None or one.bet_samples is None:
        return one
    comparison, unknown = one.comparison, one.comparison.unknown_passes
    trials = comparison.case_observations if unknown is None else unknown.case_trials
    if trials is not None and luck_misled(*trials):
        return one
    lowest, highest = one.bet_samples, None
    if one.both_ways is not None:
        worst, best = (reading.bet_samples for reading in one.both_ways)
        if worst is None or best is None:
            return one
        # The bet takes the ends by their gaps, the lower first, which is the arm's worst only where higher is better.
        lowest, highest = (worst, best) if comparison.higher_is_better else (best, worst)
    bet = direction_bet(*lowest, highest=highest)
    above, below = bet.evidence
    better, worse = (above, below) if comparison.higher_is_better else (below, above)
    update = {"basis": "direction", "p_raw": bet.p, "evidence_better": better, "evidence_worse": worse}
    return one._replace(p_raw=bet.p, direction=bet, comparison=comparison.model_copy(update=update))


def _called_by_direction(
    one: _Tested, bet: DirectionBet, size: int, equivalence_p_adjusted: float | None
) -> dict[str, object]:
    """What a comparison the direction bet read is called, in a family of ``size``: better or worse once a side's evidence
    has reached 20 for each comparison in it, the bar its interval is drawn at and the page prints.

    Every one of them has the same bar. Holm's later steps would call some at a lower one, beside an interval that reaches
    zero and under a printed bar their evidence never met.

    :param one: The comparison.
    :param bet: What that bet holds on it.
    :param size: How many comparisons its family decides.
    :param equivalence_p_adjusted: Its equivalence p, corrected; None where it has none.
    :return: Its corrected p's, its verdict, when it was decided and why it was not.
    """
    point = bet.decided_at(size / SIGNIFICANCE_ALPHA)
    verdict: ComparisonVerdict = "not_separated"
    if point is not None:
        verdict = "improved" if point[1] == one.comparison.higher_is_better else "regressed"
    elif equivalence_p_adjusted is not None and equivalence_p_adjusted < SIGNIFICANCE_ALPHA:
        verdict = "equivalent"
    return {
        "p_adjusted": min(1.0, size * bet.p),
        "equivalence_p_adjusted": equivalence_p_adjusted,
        "verdict": verdict,
        "decided_at_cases": point[0] if point is not None else None,
        "decided_evidence": point[2] if point is not None else None,
        "not_separated_reason": _held_open(one, 1.0 - SIGNIFICANCE_ALPHA / size)
        if verdict == "not_separated"
        else None,
    }


def _held_open(one: _Tested, level: float) -> str | None:
    """Why a comparison is not separated where only its unknown trials keep it from being: over the graded trials alone
    its interval at ``level`` lies on one side of zero, or the direction bet had decided it there. None otherwise."""
    unknown = one.comparison.unknown_passes
    if unknown is None:
        return None
    if one.direction is not None and one.bet_samples is not None:
        if direction_bet(*one.bet_samples).decided_at(1.0 / (1.0 - level)) is None:
            return None
        return quick_waits_on_said(
            "the control",
            "the arm",
            unread=(unknown.control, unknown.contrast),
            ran=(unknown.control_ran, unknown.contrast_ran),
            whole_pass=one.comparison.reading == "trial",
        )
    else:
        graded = one._replace(both_ways=None)
        alone = _drawn(graded, level).shown
        if alone is None or not interval_permits_separation(alone):
            return None
    return unknown_passes_said(
        "the control",
        "the arm",
        unknown=(unknown.control, unknown.contrast),
        ran=(unknown.control_ran, unknown.contrast_ran),
        whole_pass=one.comparison.reading == "trial",
    )


def _compare(
    reading: tuple[ComparisonReading, str],
    higher_is_better: bool,
    control: tuple[CellKey, dict[str, float]],
    contrast: tuple[CellKey, dict[str, float]],
    *,
    threshold: float | None,
    margin_source: Literal["measure", "run"] | None = None,
    value_range: tuple[float, float] | None = None,
    no_turn: tuple[str, ...] = (),
    contended: tuple[str, ...] = (),
    places: Mapping[str, int] | None = None,
    silent: tuple[str, ...] = (),
    observed: tuple[Mapping[str, int], Mapping[str, int]] | None = None,
    ran: tuple[_CasesRan, _CasesRan] | None = None,
    whole: tuple[Mapping[str, float], Mapping[str, float]] | None = None,
) -> _Tested:
    """Test one contrast against the control on one reading, before correction.

    Paired over the cases both cells ran when they share at least two — far more powerful, and the
    design a fixed case set exists for — else unpaired over each side's per-case values. **A reading on the range 0 to
    1 is read by the bounded test by betting, whatever its spread** (:func:`_fixed_count_test`, the bet its bounded
    interval is drawn by), which holds α at every n for every distribution on the range: a t-test on pass/fail values
    does not (on fair coin pairs at 40 cases it separated 5.28% of the time at α). **Any other reading keeps the t-test**
    (:func:`~threetears.evals.analysis.stats.composite_significance`), and where its values have no spread the bounded
    test on its declared range (:func:`~threetears.evals.analysis.stats.separation_test`). With no range such a gap is
    ``not_separated``, with ``not_separated_reason`` naming the remedy. The means, the counts and the
    delta are all over the cases the test read, and each side says how many of its own it left out, so the
    figures a reader sees are the figures the test saw. A paired comparison on a measure with a declared
    margin also runs the paired equivalence test (TOST) against it.

    :param reading: The reading's kind and name.
    :param higher_is_better: Which way is better on it.
    :param control: The control cell and its per-case values.
    :param contrast: The contrast cell and its per-case values.
    :param threshold: The measure's declared materiality threshold, which labels the delta through the one
        predicate every surface uses (:func:`~threetears.evals.kernel.metrics.materiality`) and is the
        equivalence test's margin; None for a measure that declared none and for a judged dimension.
    :param margin_source: Where ``threshold`` came from (:func:`_margin_of`), which the comparison records.
    :param value_range: The reading's declared inclusive bounds, which the equivalence test reads so its error
        rate holds on coarse values at every n (:func:`~threetears.evals.analysis.stats.paired_equivalence`),
        and which bound the interval on the delta; None where it declares none.
    :param no_turn: Which sides (``"control"``, ``"arm"``) have no turn to read a turn's time or spend over —
        every result there failed with no turn taken — so an untested comparison says that, the reason,
        rather than that too few cases carried the reading.
    :param contended: Which sides of a reading of elapsed time held latency read under concurrency, which the
        bundle withheld (:mod:`~threetears.evals.analysis.contention`) — so an untested comparison says that,
        rather than that too few cases carried the reading.
    :param places: Each case's place in the complete prefix of the campaign's committed order
        (:func:`~threetears.evals.analysis.bundle.trials.bet_places`), on a quick-path comparison (every result of a
        kind only the quick path launches, read with no plan of looks); None otherwise. Where given, a paired reading on a declared range is read by the mixture bet over its cases in
        that order (:func:`_bet_samples`), its p, its equivalence p and its interval alike.
    :param silent: Which sides (``"control"``, ``"arm"``) answered nothing (:func:`_answered_none`): every trial of
        theirs a grader read was a failure to answer, stored as a miss, so a test would read the raises as a drop. No
        test runs; the comparison is ``untested``, saying so, and states no delta, no p and no mean of a silent side.
    :param observed: How many observations each side's value per case is the mean of (:func:`_per_case`), which the
        comparison carries beside its values; None where the caller does not hold them. No test reads them.
    :param ran: The cases each side took a turn on and those it only failed on (:func:`_cases_ran`), which say why the
        other's were left out. No test reads them.
    :param whole: Both sides' values over every case each holds, where the bet has read only some of them, given as
        ``control`` and ``contrast`` (:func:`_waits_for_the_bet`): the rest are counted as left out, those both hold as waiting
        on an earlier case. None where the test is given every case.
    :return: The comparison with its adjusted p's, interval and verdict still unset, its raw p's (None where no
        test produced one) for the family's correction, and the samples the test read, for the interval.
    """
    (control_key, control_values), (contrast_key, contrast_values) = control, contrast
    a, b, paired = _test_samples(control_values, contrast_values)
    ours, theirs = ran if paired and ran is not None else (_CasesRan(), _CasesRan())
    control_held, contrast_held = whole or (control_values, contrast_values)
    waiting = sum(1 for case in control_held if case in contrast_held and case not in control_values) if whole else 0
    bet = _bet_samples(control_values, contrast_values, value_range, places) if paired and not silent else None
    # On a quick-path comparison the mixture bet reads a paired reading on its declared range, in its committed order.
    # Elsewhere, a reading on 0 to 1 is read by the bounded test whatever its spread (:func:`_fixed_count_test`; its family
    # tunes its stakes to the level its interval is read at), and any
    # other by the t-test where its values have spread and the bounded test on its range where they have none; with no
    # range a gap with no spread is not separated, and says why: the exact sign-flip p tests symmetry, not the mean (#597).
    separation = (
        _fixed_count_test(a, b, paired=paired, value_range=value_range)
        if bet is None
        else separation_test(*bet, paired=True, value_range=value_range, mixture=True)
    )
    # A side that answered nothing has only its raises to read: no test runs, so the comparison joins no family.
    p_raw = None if silent else separation.p
    hedges_g, _, _ = composite_significance(a, b, paired=paired)
    no_spread = (
        no_spread_p([exact_decimal(x) for x in a], [exact_decimal(y) for y in b], paired=paired)
        if len(a) >= 2 and len(b) >= 2
        else None
    )
    if no_spread is not None:
        # No spread, decided exactly: no finite effect size, whatever a float residue lets the t statistic say.
        hedges_g = None
    mean_a = sum(a) / len(a) if a and "control" not in silent else None
    mean_b = sum(b) / len(b) if b and "arm" not in silent else None
    untested_reason = None
    untested_state: StateOf | None = None
    if p_raw is None:
        # Named from the branch that refused, since the causes have different remedies.
        if no_turn:
            # Said ahead of a side that answered nothing, which took no turn either: on a turn's time or spend this is
            # the reason the reading itself has nothing.
            untested_reason = (
                f"every result of the {' and the '.join(no_turn)} failed with no turn taken, so there is no "
                "turn's time or spend to compare"
            )
            untested_state = StateOf(state="not_available", reason="not_recorded")
        elif silent:
            untested_reason = _answered_nothing_reason(silent)
            untested_state = StateOf(state="not_available", reason="not_recorded")
        elif contended:
            untested_reason = (
                f"the {' and the '.join(contended)}'s latency was read while other cells or runs executed beside it, "
                "so it is withheld and not compared (`latency_contended`)"
            )
            untested_state = StateOf(state="withheld", reason="measured_under_concurrency")
        elif len(a) < 2 or len(b) < 2:
            untested_reason = _TOO_FEW_COMPLETE if waiting else "fewer than two cases carry this reading on a side"
            untested_state = StateOf(state="not_available", reason="too_few")
        elif separation.refusal is None:
            untested_reason = "the values differ by less than floating point resolves, so no t statistic exists"
            untested_state = StateOf(state="not_available", reason="no_variation")
        else:
            # A move with no spread on a reading that declares no range: no test of its mean can run.
            untested_state = StateOf(state="not_available", reason="not_recorded")
    # The equivalence test only where the separation test produced a p, so each equivalence hypothesis has
    # its comparison's separation hypothesis beside it in the family (see holm_adjust's max_true).
    margin = threshold if paired and threshold and p_raw is not None else None
    # A margin with no declared range is not tested at all (#695): no test of a mean holds α without one, and
    # `equivalent` is the one claim that arms are alike. The comparison says why, naming the remedy.
    equivalence_refused = equivalence_untested_reason(margin, value_range)
    if equivalence_refused is not None:
        margin = None
    # The differences of exact values, so a float residue cannot pass for a spread nor a spread for a constant; on
    # the measure's declared range the bounded test decides either, at the error rate it states.
    ordered = (a, b) if bet is None else bet
    _, equivalence_p_raw = paired_equivalence(
        [exact_decimal(y) - exact_decimal(x) for x, y in zip(*ordered)],
        margin,
        value_range=value_range,
        mixture=bet is not None,
    )
    delta = None if mean_a is None or mean_b is None else mean_b - mean_a
    # What pairing bought: the arms' per-case correlation over exactly the cases the paired test read (#595).
    r = pairing_correlation(a, b) if paired and p_raw is not None else None
    comparison = FamilyComparison(
        reading=reading[0],
        name=reading[1],
        higher_is_better=higher_is_better,
        control=ComparedCell(
            variant_key=control_key[0],
            apparatus_class_id=control_key[1],
            n_cases=len(a),
            mean=mean_a,
            n_left_out=len(control_held) - len(a),
            n_left_unread=_left_among(theirs.answered, control_held, contrast_held),
            n_left_failed=_left_among(theirs.failed, control_held, contrast_held),
            n_left_waiting=waiting,
        ),
        contrast=ComparedCell(
            variant_key=contrast_key[0],
            apparatus_class_id=contrast_key[1],
            n_cases=len(b),
            mean=mean_b,
            n_left_out=len(contrast_held) - len(b),
            n_left_unread=_left_among(ours.answered, contrast_held, control_held),
            n_left_failed=_left_among(ours.failed, contrast_held, control_held),
            n_left_waiting=waiting,
        ),
        delta=delta,
        hedges_g=hedges_g if p_raw is not None else None,
        test=None if p_raw is None else ("paired" if paired else "unpaired"),
        pairing_correlation=None if r is None else PairingCorrelation(r=r, n_cases=len(a)),
        basis=None if silent else separation.basis,
        p_raw=p_raw,
        equivalence_margin=margin,
        margin_source=margin_source if threshold is not None else None,
        equivalence_p_raw=equivalence_p_raw,
        equivalence_untested_reason=equivalence_refused,
        # A gap with no spread on a reading with no declared range is not separated, with the refusal naming the
        # remedy; it joins no family, since no test ran to correct.
        verdict="untested" if untested_reason is not None else "not_separated",
        untested_reason=untested_reason,
        not_separated_reason=separation.refusal if untested_reason is None else None,
        materiality=None if delta is None else materiality(threshold, delta),
        # Held for the luck figure a report says, which needs no range and no test: the family's correction takes the
        # values back out where its bounded interval carries them (`case_values`).
        paired_values=(list(a), list(b)) if paired and not silent else None,
        case_observations=None if silent else _observations(control_values, contrast_values, observed),
    )
    if bet is not None and p_raw is not None and value_range is not None:
        # The graded evidence the bet holds now, each side by name: always shown, never a verdict.
        held = bet_evidence(*bet, value_range=value_range)
        if held is not None:
            up, down = held
            better, worse = (up, down) if higher_is_better else (down, up)
            comparison = comparison.model_copy(update={"evidence_better": better, "evidence_worse": worse})
    return _Tested(
        comparison,
        p_raw,
        equivalence_p_raw,
        (a, b),
        value_range,
        bet_samples=bet,
        untested_state=untested_state,
        tuned=not silent and bet is None and separation.basis == "bounded" and _reads_0_to_1(a, b, value_range),
    )


class _CasesRan(NamedTuple):
    """The cases a side ran and the setup did not lose, by what came of them.

    :ivar answered: The cases some try of which the candidate took a turn on, one it was cut off in included: a reading
        with no value there was not read.
    :ivar failed: The cases it only failed on without answering (:data:`_NO_ANSWER`).
    """

    answered: frozenset[str] = frozenset()
    failed: frozenset[str] = frozenset()


def _cases_ran(members: Iterable[ResultView]) -> _CasesRan:
    """One cell's cases by what came of its tries."""
    ran: dict[bool, set[str]] = {True: set(), False: set()}
    for result in members:
        if classify_result(result) is not ResultOutcome.INFRA_EXCLUDE:
            ran[candidate_failure_cause(result) not in _NO_ANSWER].add(result.test_case_id)
    return _CasesRan(frozenset(ran[True]), frozenset(ran[False] - ran[True]))


def _left_among(cases: Collection[str], own: Mapping[str, float], other: Mapping[str, float]) -> int:
    """How many cases of ``own`` a paired sample left out, since ``other`` holds no value on them, that are of ``cases``."""
    return sum(1 for case in own if case not in other and case in cases)


def _answered_nothing_reason(silent: Sequence[str]) -> str:
    """Why a comparison with a side that answered nothing is not tested, naming the side (``control``, ``arm``) or
    both: ``the arm failed on every case without answering, so no answer of its was graded``."""
    if len(silent) > 1:
        return (
            f"the {' and the '.join(silent)} each failed on every case without answering, so no answer of theirs was "
            "graded"
        )
    return f"the {silent[0]} failed on every case without answering, so no answer of its was graded"


#: The causes of a failed trial in which the candidate gave no answer for a grader to read: its runner raised, or its
#: model call failed. The trial counts against the arm, as ``PassCount.none_answered`` counts it.
_NO_ANSWER: frozenset[str] = frozenset({"model_failed", "code_raised"})


def _answered_none(members: Sequence[ResultView], standard: PassStandard) -> bool:
    """Whether a cell answered nothing: it has a graded trial, and on every one the candidate failed without answering
    (:func:`~threetears.evals.analysis.bundle.trials.read_trial`, the reading the scoreboard counts), so its readings
    are its raises stored as misses. ``PassCount.none_answered`` is the same rule over an arm's census."""
    graded = [reading for result in members if (reading := read_trial(result, standard)).state != "lost"]
    return bool(graded) and all(reading.state == "failed" and reading.cause in _NO_ANSWER for reading in graded)


#: Why a quick-path comparison is untested while fewer than two of its cases lead its committed order complete: the bet
#: reads the longest prefix of that order whose every case is recorded on every arm and repeat
#: (:func:`~threetears.evals.analysis.bundle.trials.bet_places`).
_TOO_FEW_COMPLETE = (
    "fewer than two cases at the head of its order have every arm and repeat recorded, and the bet reads them in that "
    "order, so there is nothing to read yet"
)


def _reads_0_to_1(a: Sequence[float], b: Sequence[float], value_range: tuple[float, float] | None) -> bool:
    """Whether a contrast is a reading on the range 0 to 1 with every value inside it, which the engine reads by the
    bounded test whatever its spread (:func:`_fixed_count_test`)."""
    return (
        value_range is not None
        and tuple(value_range) == _TRIAL_PASS_RANGE
        and all(0 <= exact_decimal(v) <= 1 for v in (*a, *b))
    )


def _fixed_count_test(
    a: Sequence[float],
    b: Sequence[float],
    *,
    paired: bool,
    value_range: tuple[float, float] | None,
    alpha: float = SIGNIFICANCE_ALPHA,
) -> SeparationReading:
    """The test a contrast is read by at the count it has, where no committed order lets a bet be read again as cases
    are added: an engine campaign's, at a fixed count or at each look of a plan.

    **A reading on the range 0 to 1, every value inside it, is read by the bounded test by betting, whatever the
    spread**: a pass rate, a check's or a goal check's rate, a pass/fail judgment, a grade declared on 0 to 1. It is
    the bet the engine's bounded interval is drawn by (:func:`~threetears.evals.analysis.stats.bounded_separation_p`
    with no mixture): paired, a bet on the differences in the order fixed by their count alone
    (:func:`~threetears.evals.analysis.stats.bet_order`), each stake tuned to that count and to ``alpha``; unpaired,
    the inversion of the unpaired bounded interval, at the cut between the two arms' bounds
    (:func:`_unpaired_bounded_p`). Its stakes are set from the values before each one, so under the
    null its capital is a nonnegative supermartingale, and by Ville's inequality its p holds α at every n for every
    distribution on the range, whatever level its stakes were tuned to. On pass/fail pairs it holds where the paired
    t-test erred above α (5.28% on fair coin pairs at 40 cases). A family re-reads it with its stakes tuned to the
    level each of its intervals is read at (:func:`_corrected_family`), so the interval excludes zero exactly where
    the p clears that level.

    **Any other reading keeps the separation test every other surface reads a gap by**
    (:func:`~threetears.evals.analysis.stats.separation_test`): the t-test where the values have spread, and the bounded
    test on its declared range where they have none. That is a reading on a wider declared range (a 1 to 5 judged
    scale), on none (cost, latency, a count), or with a value outside its range, which bounds nothing then.

    :param alpha: The two-sided level the bet's stakes are tuned to; the p is valid whatever it is.
    """
    tested = separation_test(a, b, paired=paired, value_range=value_range)
    if not _reads_0_to_1(a, b, value_range) or tested.basis == "identical":
        return tested
    p = rate_luck(a, b, paired=paired, edge=alpha)
    return tested if p is None else tested._replace(p=p, basis="bounded", refusal=None)


def rate_luck(a: Sequence[float], b: Sequence[float], *, paired: bool, edge: float) -> float | None:
    """The bounded test's two-sided p between two sides' per-case values on 0 to 1, its stakes tuned to ``edge``.

    :param a: The control's per-case values.
    :param b: The arm's, aligned with ``a`` where ``paired``.
    :param paired: Whether the two are over the same cases.
    :param edge: The two-sided level it is to be read at; the p is valid whatever it is.
    :return: The p; None with too few values to read one.
    """
    if paired:
        return bounded_separation_p(a, b, paired=True, value_range=_TRIAL_PASS_RANGE, alpha=edge)
    return _unpaired_bounded_p(a, b, edge)


#: Bisection steps over the cut between two unpaired means (:func:`_unpaired_bounded_p`).
_CUT_STEPS = 40


def _unpaired_bounded_p(a: Sequence[float], b: Sequence[float], alpha: float) -> float | None:
    """The two-sided p of the bounded test between two unpaired samples on 0 to 1, read at the cut the engine's
    unpaired bounded interval reads (:func:`~threetears.evals.analysis.stats.bounded_difference_interval`): each arm's
    mean bounded on its own by the bet with stakes tuned to ``alpha``/4, as that interval's ends are.

    One direction (``mean(b) > mean(a)``) is shown at a cut ``c`` where the bet rejects ``mean(a) ≥ c`` and the bet
    rejects ``mean(b) ≤ c``; its p is twice the least, over every cut, of the larger of the two. Under a null with
    ``mean(b) ≤ mean(a)`` every cut has one of the two true, and each bet's p only falls as its null moves away from the
    truth, so that least is at least the smaller of the two bets' p's at the true means, each valid: the direction's p
    holds its level. The two-sided p is twice the smaller direction's. The interval at ``1 − alpha`` excludes zero only
    where some cut lies between one arm's upper end and the other's lower end, each at ``alpha``/4, so the p is then
    below ``alpha``: a contrast never reads not separated beside an interval that excludes zero.

    :return: The p, in ``[0, 1]``; None with fewer than two values a side.
    """
    if len(a) < 2 or len(b) < 2:
        return None
    level = alpha / 4.0

    def direction(lower: Sequence[float], upper: Sequence[float]) -> float:
        negated = [-exact_decimal(v) for v in lower]

        def below(cut: float) -> float:  # the bet against mean(lower) >= cut
            return bounded_mean_p(negated, -cut, (-1.0, 0.0), alpha=level)

        def above(cut: float) -> float:  # the bet against mean(upper) <= cut
            return bounded_mean_p(upper, cut, (0.0, 1.0), alpha=level)

        # ``below`` falls and ``above`` rises as the cut rises: the larger of the two is least where they cross.
        low, high = 0.0, 1.0
        least = min(max(below(cut), above(cut)) for cut in (low, high))
        for _ in range(_CUT_STEPS):
            middle = (low + high) / 2.0
            left, right = below(middle), above(middle)
            least = min(least, max(left, right))
            if left > right:
                low = middle
            else:
                high = middle
        return min(1.0, 2.0 * least)

    return min(1.0, 2.0 * min(direction(a, b), direction(b, a)))


def _bet_samples(
    control_values: Mapping[str, float],
    contrast_values: Mapping[str, float],
    value_range: tuple[float, float] | None,
    places: Mapping[str, int] | None,
) -> tuple[list[float], list[float]] | None:
    """The paired samples the mixture bet reads, over the cases of the campaign's complete prefix both sides carry the
    reading on, in its committed order (``places``): None where no bet reads this comparison — no ``places`` (the aspect
    is not a quick-path comparison), no declared range, fewer than two shared cases, or a value outside the range,
    which bounds nothing then. Fewer than two cases in the prefix leave the bet nothing to read yet
    (:data:`_TOO_FEW_COMPLETE`).

    The order is fixed before any answer, each launch's new cases appended
    (:func:`~threetears.evals.analysis.bundle.trials.committed_order`), and the prefix only grows, so a later reading's
    bet is the earlier one's with more cases after it, one capital read again.
    """
    if places is None or value_range is None:
        return None
    cases, _, paired = contrast_cases(control_values, contrast_values)
    if not paired:
        return None
    cases = [case for case in cases if case in places]
    cases.sort(key=lambda case: (places[case], case))
    control = [control_values[case] for case in cases]
    contrast = [contrast_values[case] for case in cases]
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    if high <= low or any(not low <= exact_decimal(v) <= high for v in (*control, *contrast)):
        return None
    return control, contrast


def _waits_for_the_bet(
    control_values: Mapping[str, float],
    contrast_values: Mapping[str, float],
    value_range: tuple[float, float] | None,
    places: Mapping[str, int] | None,
) -> bool:
    """Whether some case both sides hold waits on an earlier one the bet has not read (:func:`_bet_samples`), so that a
    figure over every shared case would rest on more than the bet did."""
    if places is None or _bet_samples(control_values, contrast_values, value_range, places) is None:
        return False
    return any(case in contrast_values and case not in places for case in control_values)


def _margin_of(
    reading: tuple[ComparisonReading, str], catalog: Mapping[str, MetricDescriptor], run_margins: Mapping[str, float]
) -> tuple[float | None, Literal["measure", "run"] | None]:
    """A reading's margin and where it came from: the descriptor's threshold, else its runs' declared margin.

    A core rate measure's descriptor declares none (:data:`~threetears.evals.kernel.metrics.RUN_MARGIN_MEASURES`),
    so the two never both exist for one measure. A judged dimension and the overall pass rate have neither.
    """
    if reading[0] != "measure":
        return None, None
    declared = catalog[reading[1]].materiality_threshold
    if declared is not None:
        return declared, "measure"
    if (margin := run_margins.get(reading[1])) is not None:
        return margin, "run"
    return None, None


#: What a comparison read by the mixture bet lets a reader do, what it costs, and exactly what it leaves out: the one
#: sentence every surface says it in (the print under a comparison's first line, the family's disclosure on its page and
#: in its bundle), on a quick-path comparison whose family the bet read. It covers the family's comparisons the bet read,
#: and only those: their verdicts, p's and intervals. A guardrail's held or undecided, a floor's held, each arm's own
#: rate interval, the gate's exit status, cost and latency are read at the cases run so far, and it names each of them
#: as not covered. It is said of the store that keeps the runs, so it is true wherever it is read: the quick path
#: continues one comparison run again into the store that holds it by running only the cases appended
#: (:mod:`threetears.evals.quick.continuation`), so a reading after more cases is the same bet read later, and where the
#: runs were kept in memory there is no such store, which the print says in its place
#: (:data:`~threetears.evals.quick.continuation.UNKEPT_SENTENCE`). Each clause is held by a seeded simulation in
#: ``tests/test_rereadable_bet.py``: the error at most α over re-runs of the quick path as cases are added, the same
#: re-runs re-drawing every case exceeding it, and a single read's power against the bounded test read once.
REREAD_SENTENCE = (
    "Where its runs are kept in a store that outlives the run (a file, or a host's), add cases to the end and run it "
    "again into that store as often as you like: each comparison of the arms on a pass rate, or on a score within its "
    "declared range, keeps its error however many times it is read, and a single read gives up some power for that. "
    "Reading often is safe, but it does not make every difference show: a small one may never be called here however many "
    "cases are added, and a planned campaign is the place for it. Guardrails, floors, each arm's own rate, cost, latency "
    "and the exit status are read at the cases run so far, so reading them again is not covered."
)


#: What such a family's disclosure closes on in its place, and the print says, where the cases of every comparison it is
#: decided on disagree: the change over all of them is one an earlier read ruled out, and no later case undoes that.
RESTART_SENTENCE = (
    "The earlier cases and the later ones show different changes, which adding more cannot settle: run it again as a new "
    "comparison."
)


def redrawn_sentence(
    cells: int, cut: int, taken_up: int = 0, taken_up_cut: int = 0, continued: int = 0, continued_cut: int = 0
) -> str:
    """How many of a comparison's cells recorded no answer and run again, or ran again, as a running total over every
    run of it, and how many of those were cut while they ran: the one owner of the sentence, which the print of a
    continued quick-path comparison and every family's disclosure on the page and in the bundle say, of the one count
    (:func:`~threetears.evals.analysis.bundle.trials.redrawn_cells`, whose fields are these arguments in order).

    A row records no answer when its cell was cut while it ran (a second interrupt, or a shutdown, cancelled its run),
    the account refused its call, or the provider did not serve its model
    (:func:`~threetears.evals.kernel.result_condition.runs_again`). Each cell is said as it stands: one still to run
    again "runs again when it is continued"; one a take-up ran again "ran again when its run was taken up"; one a later
    launch answered "ran again when the comparison was continued". A cut cell drawn afresh can lean the reading where a
    slow answer is a wrong one, which a refused or unserved call, turned away before any answer, cannot.

    :param cells: The cells with no answer yet, over all its runs, each once.
    :param cut: How many of them were cut while they ran.
    :param taken_up: The cells a take-up ran again.
    :param taken_up_cut: How many of them had been cut.
    :param continued: The cells a later launch of the comparison ran again.
    :param continued_cut: How many of them had been cut.
    :return: The sentence.
    """
    said: list[str] = []
    if cells:
        counted = (
            f"{cells} cell{'s' if cells != 1 else ''} of this comparison recorded no answer (a running total over its "
            f"runs), and each runs again when it is continued"
        )
        if cut:
            whom = "it was" if cells == 1 else f"{cut} of them {'was' if cut == 1 else 'were'}"
            said.append(
                f"{counted}; {whom} cut while running, by an interrupt or a shutdown, and a cut cell drawn afresh can "
                "lean the reading where a slow answer is a wrong one."
            )
        else:
            said.append(
                f"{counted}: {'calls' if cells != 1 else 'a call'} the account refused or the provider did not serve."
            )
    for ran, ran_cut, when in (
        (taken_up, taken_up_cut, "when its run was taken up"),
        (continued, continued_cut, "when the comparison was continued"),
    ):
        if ran_cut:
            said.append(
                f"{ran_cut} cell{'s' if ran_cut != 1 else ''} of this comparison {'were' if ran_cut != 1 else 'was'} "
                f"cut while running, by an interrupt or a shutdown, and ran again {when} (a running total over its runs)."
            )
        if ran - ran_cut:
            turned = ran - ran_cut
            said.append(
                f"{turned} cell{'s' if turned != 1 else ''} of this comparison recorded no answer "
                f"({'calls' if turned != 1 else 'a call'} the account refused or the provider did not serve) and ran "
                f"again {when} (a running total over its runs)."
            )
    if (taken_up_cut or continued_cut) and not cut:
        said.append("A cut cell drawn afresh can lean the reading where a slow answer is a wrong one.")
    return " ".join(said)


def undo_lowering_ignored(family: ComparisonFamily, declared: AspectDeclaration | None) -> bool:
    """Whether ``family``'s advice ignored a switch declared easy to undo after the results, its aspect having declared
    it hard before them (:data:`~threetears.evals.analysis.style.UNDO_LOWERING_IGNORED_SENTENCE`): the aspect records the
    ignored lowering (``undo_ignored``) and the family read advice.

    :param family: The family.
    :param declared: What its campaign declared, as its aspect reads it.
    :return: Whether a late lowering was ignored.
    """
    return declared is not None and declared.undo_ignored is not None and family.advice_bar is not None


def read_by_bet(family: ComparisonFamily) -> bool:
    """Whether the mixture bet read some comparison of ``family``, a quick-path comparison's, so it may be read again as
    cases are appended (:data:`REREAD_SENTENCE`).

    Read off what the family stores of its correction, its ``disclosure``, which this module composes
    (:func:`_family_disclosure`) and which closes on :data:`REREAD_SENTENCE`, or on :data:`RESTART_SENTENCE` where only a new
    comparison would help, exactly where the bet read it: a reader reads it as the page shows it. Whether the bet reads a campaign at all is
    decided from its stored origin, kinds and case lists when its bundle is assembled
    (:func:`~threetears.evals.analysis.bundle.trials.bet_places`).

    :param family: The family.
    :return: Whether the bet read it.
    """
    return family.disclosure.endswith((REREAD_SENTENCE, RESTART_SENTENCE))


def _family_disclosure(
    family_size: int,
    n_untested: int,
    alpha: float,
    *,
    n_equivalence: int = 0,
    campaign_wide: bool = False,
    looks: int | None = None,
    rereadable: bool = False,
    redrawn: RedrawnCells = RedrawnCells(),
    by_direction: int = 0,
) -> str:
    """The sentence a writer quotes about one family, composed from what the family holds: under a plan of ``looks``
    looks, ``alpha`` is the level each look reads at, and what the intervals hold together is stated over the plan.
    It says how many of the comparison's cells recorded no answer and ran or run again (:func:`redrawn_sentence`),
    where any did; how many the bet on which way each case falls reads (``by_direction``), and the evidence that calls
    one; and where the bet read it (``rereadable``), it closes on :data:`REREAD_SENTENCE`. Over every reading
    (``campaign_wide``) it opens on what a quick comparison that asks no question is decided on, the one family of them a page
    prints as it is composed here: a campaign's says its own once its rows are called (:func:`called_together`)."""
    asked = "the campaign holds" if campaign_wide else "this question asks about"
    plural = family_size != 1
    if family_size == 0:
        sentence = f"No comparison {asked} carried a p, so it supports no separation between arms."
    elif by_direction == family_size:
        sentence = (
            f"{family_size} comparison{'s' if plural else ''} {asked} carried a p, {'each' if plural else 'and is'} read by a "
            f"bet on which way each case falls: {'one' if plural else 'it'} is called better or worse once its evidence "
            f"reaches {format_number(family_size / alpha)}"
            + (f" ({format_number(1 / alpha)} for each of them)" if plural else "")
            + f", which at most {format_number(100 * alpha)}% of campaigns whose versions behave alike ever do"
            f"{' on any of them' if plural else ''}, however often they are read. Each interval is at "
            f"{format_number(100 * (1 - alpha / family_size))}%: the gaps that bet leaves open now."
        )
    else:
        equivalence = (
            f", with {n_equivalence} equivalence test{'s' if n_equivalence != 1 else ''} against a declared margin,"
            if n_equivalence
            else ""
        )
        sentence = (
            f"{family_size} comparison{'s' if family_size != 1 else ''} {asked} carried a p and "
            f"{'were' if family_size != 1 else 'was'}{equivalence} corrected together by Holm's method at "
            f"α={format_number(alpha)}; a separation stands only where the adjusted p is below it and the interval "
            f"excludes zero. Each interval "
            f"is at {format_number(100 * (1 - alpha / family_size))}%, so the family's intervals hold together at "
            + (
                f"{format_number(100 * (1 - alpha))}%."
                if looks is None
                else (
                    f"{format_number(100 * (1 - alpha * looks))}% over the {looks} looks its design plans, where each "
                    "look's cases were fixed before its data; where cases were added as a reading asked, that holds "
                    "only as far as the caveat on looks says."
                )
            )
        )
    if 0 < by_direction < family_size:
        sentence += (
            f" {by_direction} of them {'is' if by_direction == 1 else 'are'} read by a bet on which way each case falls, "
            f"and called once {'its' if by_direction == 1 else 'their'} evidence reaches {format_number(family_size / alpha)}, {format_number(1 / alpha)} for each comparison."
        )
    if n_untested:
        sentence += f" {n_untested} more could not be tested; each says why."
    if redrawn.any:
        sentence += f" {redrawn_sentence(*redrawn)}"
    if rereadable:
        sentence += f" {REREAD_SENTENCE}"
    return f"{UNASKED_QUICK_SENTENCE} {sentence}" if campaign_wide else sentence


def _interval_withholds(interval: tuple[float, float] | None, *, rate: bool) -> str:
    """Why a comparison whose adjusted p is below the family's alpha is not separated: its interval reaches zero, or a
    rate has no bounded interval at all."""
    if interval is None:
        return (
            "the adjusted p is below the family's alpha, but no bounded interval exists on this rate, so no difference "
            "is shown"
        )
    drawn = "the bounded interval on this rate" if rate else "the interval on the difference"
    return f"the adjusted p is below the family's alpha, but {drawn} reaches zero, so no difference is shown"


#: Why a secondary reading of a quick-path comparison carries no verdict: the one sentence its comparisons say it in.
_SECONDARY_READING = "a secondary reading, which the question leaves open"

#: Why a lead of a campaign carries no verdict: the one sentence its comparisons say it in.
_LEAD_READING = "a lead, which this aspect is not decided on"


def _interval_fields(one: _Tested, drawn: _Drawn) -> dict[str, object]:
    """What a comparison states of its interval as ``drawn``: the interval and its method, the bounded one, and the
    per-case values under whichever name its interval leaves them to."""
    control_sample, contrast_sample = one.samples
    interval, bounded, on_bounded = drawn
    return {
        "interval": interval,
        "interval_basis": None
        if interval is None
        else "direction"
        if one.direction is not None
        else ("bounded" if on_bounded else "t"),
        "bounded_interval": bounded,
        # What the bounded interval read, so a projection can read it again at more cases.
        "case_values": None if bounded is None else (list(control_sample), list(contrast_sample)),
        "paired_values": one.comparison.paired_values if bounded is None else None,
    }


def _uncalled(reason: str) -> dict[str, object]:
    """What a comparison that decides nothing states: no corrected p, and no verdict, for ``reason``."""
    return {
        "p_adjusted": None,
        "equivalence_p_adjusted": None,
        "verdict": "not_separated",
        "not_separated_reason": reason,
    }


def _lead_family(
    aspect: str | None,
    axes: list[MeritAxis],
    tested: list[_Tested],
    *,
    looks: int | None,
    redrawn: RedrawnCells,
) -> ComparisonFamily | None:
    """An aspect's leads: every reading beside the ones it is decided on
    (:func:`~threetears.evals.analysis.bundle.deciding.what_decides`), each with its own figures and none of them called.

    A lead keeps its estimate, its interval read on its own at the level one look is read at, and its test's own p. It
    carries no corrected p and no verdict, as a quick comparison's secondary readings do, so no correction across them is
    owed and nothing that decides reads one.

    :return: The leads, or None where the aspect has none.
    """
    if not tested:
        return None
    planned = looks if looks is not None and looks > 1 else None
    alpha = looks_alpha(planned)
    level = 1.0 - alpha
    comparisons = [one.comparison if one.p_raw is None else _lead(one, alpha) for one in tested]
    n_untested = sum(1 for comparison in comparisons if comparison.verdict == "untested")
    disclosure = f"{_LEADS} Each interval is at {format_number(100 * level)}%, read on its own."
    if n_untested:
        disclosure += f" {n_untested} could not be tested; each says why."
    if redrawn.any:
        disclosure += f" {redrawn_sentence(*redrawn)}"
    return ComparisonFamily(
        aspect=aspect,
        merit_axes=axes,
        look_alpha=alpha if planned is not None else None,
        family_size=0,
        interval_level=level if len(comparisons) > n_untested else None,
        n_untested=n_untested,
        comparisons=comparisons,
        disclosure=disclosure,
    )


def _lead(one: _Tested, alpha: float) -> FamilyComparison:
    """A reading that decides nothing, as it is shown: its own figures, its interval read on its own, called nothing."""
    read = _in_every_reading(_tuned_to(one, alpha) if one.tuned else one)
    return read.comparison.model_copy(
        update={**_interval_fields(read, _drawn(read, 1.0 - alpha)), **_uncalled(_LEAD_READING)}
    )


def _is_primary(one: _Tested, primary: str) -> bool:
    """Whether a tested comparison is the question's primary reading: its name, never the overall pass rate, read by
    the bet with a p."""
    comparison = one.comparison
    return (
        comparison.name == primary
        and comparison.reading != "trial"
        and one.bet_samples is not None
        and one.p_raw is not None
    )


#: Why the question's own reading reads untested where no declared range bounds it: the bet that decides a quick-path
#: comparison reads only a reading on a declared range, and with a question asked nothing else decides it.
_PRIMARY_NEEDS_RANGE = (
    "the question's reading declares no range, so the bet a question is decided by cannot read it, and nothing else "
    "decides it; declare its range (grader(..., range=(low, high))) for it to be decided"
)

#: The sentence a quick-path comparison whose question, control or margin was set after its first result says, on the
#: print under its first line and in its family's disclosure on the page: it reads the even hedge, no lean.
LATE_QUESTION_SENTENCE = (
    "The question was set after these results were in, so it is read two-sided, with no lean toward the side it asks "
    "about: a lean chosen after the readings were seen would be a second look."
)


#: The same, where the direction bet decides the question's reading: that bet leans no way whenever it was asked.
_LATE_YES_NO_QUESTION = (
    "The question was set after these results were in. What its decision promises, that at most 1 comparison in 20 of "
    "versions that behave alike decides anything, does not cover a choice made after them."
)


def late_question_said(family: ComparisonFamily) -> str | None:
    """What a quick comparison says of a question, control or margin set after its first result; None where it was set
    before, or no question is asked.

    :param family: The comparison's family.
    :return: The sentence.
    """
    if family.primary is None or family.lean is not None:
        return None
    by_direction = any(one.name == family.primary and one.basis == "direction" for one in family.comparisons)
    return _LATE_YES_NO_QUESTION if by_direction else LATE_QUESTION_SENTENCE


def _toward_of(lean: Literal["better", "worse"] | None, higher_is_better: bool) -> float:
    """The share of the bet staked on the contrast arm's mean rising: :data:`DECLARED_DIRECTION_SHARE` on the side the
    question leans to, by the reading's direction; the even hedge with no lean."""
    if lean is None:
        return 0.5
    rising = (lean == "better") == higher_is_better
    return DECLARED_DIRECTION_SHARE if rising else 1.0 - DECLARED_DIRECTION_SHARE


def _decision_point(one: _Tested, toward: float, level: float) -> tuple[ComparisonVerdict, int, float] | None:
    """Where the bet over a comparison's samples first reached ``1/level`` staked ``toward`` the arm rising: the verdict
    the side that carried it reads as, the paired cases it took, and that side's evidence then; None where it never did.
    Where some trial's pass is unknown, where every reading of it had, on one side; None where any had not.
    """
    if one.both_ways is not None:
        points = [_decision_point(reading._replace(both_ways=None), toward, level) for reading in one.readings]
        decided = [point for point in points if point is not None]
        if len(decided) < len(points) or len({point[0] for point in decided}) > 1:
            return None
        return max(decided, key=lambda point: point[1])
    if one.bet_samples is None or one.value_range is None:
        return None
    held = bet_decided_at(*one.bet_samples, value_range=one.value_range, toward=toward, alpha=level)
    if held is None:
        return None
    cases, upward, evidence = held
    verdict: ComparisonVerdict = "improved" if upward == one.comparison.higher_is_better else "regressed"
    return verdict, cases, evidence


def _tilted_p(one: _Tested, toward: float) -> float:
    """The p of the mixture bet staked ``toward`` the arm rising: the largest over the readings the comparison's unknown
    trials leave open, and 1 where those differ in direction (:func:`_in_every_reading`)."""
    if one.both_ways is not None:
        ways = {gap_way(*reading.samples) for reading in one.readings}
        return (
            max(_tilted_p(reading._replace(both_ways=None), toward) for reading in one.readings)
            if len(ways) == 1
            else 1.0
        )
    if one.bet_samples is None or one.value_range is None:
        return 1.0
    p = bounded_separation_p(*one.bet_samples, paired=True, value_range=one.value_range, mixture=True, toward=toward)
    return 1.0 if p is None else p


def _primary_family(
    aspect: str,
    axes: list[MeritAxis],
    tested: list[_Tested],
    primary: str,
    *,
    lean: Literal["better", "worse"] | None,
    redrawn: RedrawnCells = RedrawnCells(),
) -> ComparisonFamily:
    """A quick-path comparison's family, its question asked: decided on the primary reading alone, every other reading
    shown and decided on nothing. One rule whatever the readings hold: the family never falls back to a correction
    across readings while a question is asked.

    **A yes/no primary** is read by the bet on which way each case falls (:func:`_by_direction`), which leans no way: an arm
    is ``improved`` or ``regressed`` once a side's evidence reaches 20 for each arm (:func:`_called_by_direction`), with
    its interval at ``1 − α/m`` (:meth:`~threetears.evals.analysis.stats.DirectionBet.interval`), which leaves zero out
    exactly there. The advice, the decision and the printed bar read that one figure.
    A margin's equivalence test and its ``bounded_interval`` stay the mixture bet's, at the level below
    (``bounded_level``). An arm whose repeats are too uneven for that bet is read as a score is, and its row says its own
    level.

    **A score** is the question's first grader's reading, tested by the mixture bet staked
    :data:`~threetears.evals.analysis.stats.DECLARED_DIRECTION_SHARE` toward the side the question asks about
    (``lean``: ``better`` for whether the arm does better, ``worse`` for a question with a margin, a gate, so a
    regression decides at about 22 and a gain needs about 200), the rest the other way; with no lean (a question, control
    or margin set after the first result) the even hedge. It is read at α with no correction across readings; with
    several arms, Holm across the arms, its equivalence test with them where a margin is declared, capped at the arms'
    count. Its p is that bet's (``p_raw``, and ``p_adjusted`` after Holm). It is ``improved`` or ``regressed`` where the
    adjusted p is below α and its interval leaves zero out, by the side whose capital carried the bet to its level
    (``decided_at_cases`` says when, and ``decided_evidence`` that side's e-value then). A
    primary the bet cannot read (no declared range, or no test could run) reads ``untested`` with its reason and its
    state from the shared closed set.

    **A score's interval** is the even hedge's confidence sequence, every difference no read so far has ruled out
    (:func:`~threetears.evals.analysis.stats.bounded_difference_interval`). Where the bet leans it is at ``1 − 2α/m`` over
    its ``m`` arms (90% for one arm), each end a ``1 − α/m`` one-sided bound at every count at once, and is not the tilted
    capital's. Where it leans no way it is at ``1 − α/m``, the bet the call is made on.

    **A call stands while the change over all the cases is one every read allows**: an arm whose cases disagree is called
    neither way (:func:`_held`).

    **Every other reading is secondary** (:data:`_SECONDARY_READING`): its estimate, its interval at the same level and
    its evidence are shown, and it carries no adjusted p and no verdict, so no correction across readings is owed.

    :param aspect: The aspect whose question the family serves.
    :param axes: The question's merit axes.
    :param tested: The family's comparisons, tested and uncorrected.
    :param primary: The question's first grader's reading, by name.
    :param lean: The side the question asks about, or None for the even hedge.
    :param redrawn: The comparison's cells that recorded no answer, by where each stands (:class:`RedrawnCells`).
    :return: The family.
    """
    alpha = SIGNIFICANCE_ALPHA
    tested = [_in_every_reading(one) for one in tested]
    decided = [one for one in tested if _is_primary(one, primary)]
    arms = max(1, len(decided))
    by_direction = [one for one in decided if one.direction is not None]
    tilted: dict[int, float] = {}
    raw: list[float] = []
    for one in decided:
        toward = _toward_of(lean, one.comparison.higher_is_better)
        tilted[id(one)] = one.direction.p if one.direction is not None else _tilted_p(one, toward)
        raw.append(tilted[id(one)])
        if one.equivalence_p_raw is not None:
            raw.append(one.equivalence_p_raw)
    adjusted = iter(holm_adjust(raw, max_true=arms)) if raw else iter(())
    margin_level = 1.0 - 2.0 * alpha / arms
    # A bet that leans is not the one its interval inverts, whose ends are each read at α/m; one that leans no way is.
    leaning = lean is not None and not by_direction
    interval_level = margin_level if leaning else 1.0 - alpha / arms
    bar = arms / (2.0 * alpha) if leaning else arms / alpha
    n_equivalence = sum(1 for one in decided if one.equivalence_p_raw is not None)
    comparisons = []
    for one in tested:
        comparison = one.comparison
        is_primary = comparison.name == primary and comparison.reading != "trial"
        if is_primary and not _is_primary(one, primary):
            # The question's reading the bet cannot read: untested, saying why, and no other reading stands in for it.
            unread = one.p_raw is not None
            comparisons.append(
                comparison.model_copy(
                    update={
                        "verdict": "untested",
                        "untested_reason": (
                            _PRIMARY_NEEDS_RANGE
                            if unread
                            else comparison.untested_reason or comparison.not_separated_reason or _PRIMARY_NEEDS_RANGE
                        ),
                        "state": (
                            StateOf(state="not_available", reason="not_recorded")
                            if unread
                            else one.untested_state or StateOf(state="not_available", reason="not_recorded")
                        ),
                        "p_raw": None,
                        "p_adjusted": None,
                        "equivalence_p_raw": None,
                        "equivalence_p_adjusted": None,
                        "not_separated_reason": None,
                    }
                )
            )
            continue
        if one.p_raw is None:
            comparisons.append(comparison)
            continue
        # An arm of a yes/no question that its bet cannot read is drawn at the level the mixture bet decides it at.
        own_level = is_primary and lean is not None and bool(by_direction) and one.direction is None
        level = margin_level if own_level else interval_level
        update = _interval_fields(one, _drawn_by_its_bet(one, bar=bar, level=level, margin_level=margin_level))
        if own_level:
            update["interval_level"] = margin_level
        if is_primary:
            p_raw = tilted[id(one)]
            p_adjusted = next(adjusted)
            equivalence_p_adjusted = next(adjusted) if one.equivalence_p_raw is not None else None
            if one.direction is not None:
                update |= _called_by_direction(one, one.direction, arms, equivalence_p_adjusted)
                comparisons.append(comparison.model_copy(update=update))
                continue
            verdict: ComparisonVerdict = "not_separated"
            point = None
            # Of several arms Holm decides the later ones at more than the level each interval is drawn at, so a call is
            # read off the arm's interval as well, or it could stand beside one that reaches zero.
            if p_adjusted < alpha and interval_permits_separation(_drawn(one, level).shown):
                # The level this reading was decided at once Holm across the arms is applied: alpha where one arm is. With no
                # lean it is its interval's, whose bar it had to clear as well.
                step = alpha * p_raw / p_adjusted if p_adjusted > 0 else alpha
                step = min(1.0, step) if lean is not None else alpha / arms
                point = _decision_point(one, _toward_of(lean, comparison.higher_is_better), step)
            if point is not None:
                verdict = point[0]
            elif equivalence_p_adjusted is not None and equivalence_p_adjusted < alpha:
                verdict = "equivalent"
            update |= {
                "p_raw": p_raw,
                "p_adjusted": p_adjusted,
                "equivalence_p_adjusted": equivalence_p_adjusted,
                "verdict": verdict,
                "decided_at_cases": point[1] if point is not None else None,
                "decided_evidence": point[2] if point is not None else None,
            }
            if verdict == "not_separated" and (open_for := _held_open(one, level)) is not None:
                update["not_separated_reason"] = open_for
        else:
            update |= _uncalled(_SECONDARY_READING)
        comparisons.append(comparison.model_copy(update=update))
    n_untested = sum(1 for comparison in comparisons if comparison.verdict == "untested")
    return ComparisonFamily(
        aspect=aspect,
        merit_axes=axes,
        correction="bonferroni" if by_direction and len(by_direction) == len(decided) else "holm",
        alpha=alpha,
        family_size=len(decided),
        n_equivalence_tests=n_equivalence,
        interval_level=interval_level,
        bounded_level=None if leaning else margin_level,
        n_untested=n_untested,
        comparisons=comparisons,
        disclosure=_primary_disclosure(
            primary,
            arms,
            n_untested,
            alpha,
            lean=lean,
            redrawn=redrawn,
            uneven=len(decided) - len(by_direction) if by_direction else None,
        ),
        primary=primary,
        lean=lean,
    )


class _AdviceRule(NamedTuple):
    """How a quick-path comparison reads its advice: the reading it advises on (the first grader's, which the first
    line leads on; None where none is filed), the switch's ease of undoing as declared, whether a lowering declared
    after the results was ignored (the disclosure says so), and the question's margin as declared, in points of a
    0-100 rate (None where it declares none), read on the reading's own range (:func:`question_margin`)."""

    reading: str | None = None
    undo: Literal["easy", "hard"] = "easy"
    ignored: bool = False
    points: float | None = None


def _past_its_margin(one: _Tested, rule: _AdviceRule) -> LostTrials | None:
    """What the trials the setup lost leave open of the claim that the arm is no worse than the question's margin
    (:func:`~threetears.evals.analysis.shown.lost_trials`); None where they leave nothing open, or it has none."""
    if one.value_range is None or rule.points is None:
        return None
    return one.lost(margin=question_margin(rule.points, one.value_range))


def _parted(one: _Tested, level: float) -> bool:
    """Whether the change over all of a comparison's cases lies outside the interval its bet draws at ``level`` from every
    read of them so far, or no gap is left in it: the earlier cases and the later ones then show different changes, and
    neither can speak for them all. Its trials nobody could read are left out."""
    if one.bet_samples is None:
        return False
    drawn = (
        _drawn(one._replace(both_ways=None), level).shown
        if one.direction is None
        else direction_bet(*one.bet_samples).interval(1.0 / (1.0 - level))
    )
    control, contrast = one.bet_samples
    change = math.fsum(theirs - ours for ours, theirs in zip(control, contrast, strict=True)) / len(control)
    return not interval_holds(drawn, change)


def _row_held(
    comparison: FamilyComparison, one: _Tested, *, level: float, decides: bool, rule: _AdviceRule
) -> tuple[HeldBack, str] | None:
    """Why a quick comparison's row can claim nothing, whatever its evidence, and how its reason says it; None where nothing
    holds it. Whatever holds it, a call it makes with no interval to stand on, or one its trials could undo, is no call.

    - **The cases disagree** (:func:`_parted`): both sides have been called, or the change over all the cases is one an
      earlier read ruled out.
    - **Trials nobody read could make them disagree**: counted at one end or the other.
    - **The trials the setup lost leave its gap open** (:func:`~threetears.evals.analysis.shown.lost_trials`), on a row that
      is called or whose evidence advises a switch: one that claims nothing holds nothing they could undo. On a question
      with a margin, one advised as a switch, or shown no worse, waits for the trials that could take it past the margin
      (:func:`_past_its_margin`), and that is read first: it is what the question asks.

    :param comparison: The row, corrected and advised.
    :param one: Its comparison as it was tested.
    :param level: The level its interval is drawn at.
    :param decides: Whether its family is decided on it.
    :param rule: How its advice is read.
    :return: Why, and the reason.
    """
    switched, margined = comparison.advice == "switch", rule.points is not None and comparison.advice is not None
    if (
        margined
        and comparison.verdict not in ("improved", "regressed")
        and (switched or comparison.verdict == "equivalent")
    ):
        if (lost := _past_its_margin(one, rule)) is not None:
            return "lost", f"{_lost_said(lost)}; {_RUN_AGAIN}"
        switched = False
    if _parted(one, level):
        return "disagree", _HELD_BACK["disagree"]
    unknown = comparison.unknown_passes
    called = comparison.verdict in ("improved", "regressed")
    if (
        unknown is not None
        and (called or switched)
        and any(_parted(reading._replace(direction=one.direction), level) for reading in one.both_ways or ())
    ):
        return "unread", quick_waits_on_said(
            "the control",
            "the arm",
            unread=(unknown.control, unknown.contrast),
            ran=(unknown.control_ran, unknown.contrast_ran),
            whole_pass=comparison.reading == "trial",
        )
    if decides and (called or switched) and (lost := one.lost()) is not None:
        return "lost", f"{_lost_said(lost)}; {_RUN_AGAIN}"
    return None


def _held(family: ComparisonFamily, tested: Sequence[_Tested], rule: _AdviceRule) -> ComparisonFamily:
    """``family``, a quick comparison's, corrected and advised, with each row that can claim nothing (:func:`_row_held`)
    called neither better nor worse, given no interval and advised to keep the control, whichever bet read it.

    What a margin reads on it stands, as a campaign's does: "no worse than a margin" is read by its own test, and its
    advice with it. Two things end that. Where the cases disagree on that test too
    (:func:`~threetears.evals.analysis.stats.interval_holds`), it is not equivalent either, and is advised to keep the
    control; and so is one the lost trials could take past its margin. A row held for its lost trials is never equivalent: a
    version whose failing answers are the ones its grader cannot read looks no worse for the same reason it looks better.

    :param family: The family.
    :param tested: Its comparisons as they were tested, in its order.
    :param rule: How its advice is read.
    :return: It.
    """
    comparisons = []
    for comparison, one in zip(family.comparisons, tested, strict=True):
        level = comparison.interval_level or family.interval_level
        if one.bet_samples is None or comparison.p_raw is None or level is None:
            comparisons.append(comparison)
            continue
        margined = rule.points is not None and comparison.advice is not None
        held = _row_held(
            comparison,
            one,
            level=level,
            decides=comparison.p_adjusted is not None,
            rule=rule,
        )
        could_pass = margined and _past_its_margin(one, rule) is not None
        if held is None:
            # A drop its lost trials cannot close is called worse, and what they leave open is only that it is within the
            # margin.
            shown_worse = could_pass and comparison.verdict == "regressed"
            kept = {"advice": "keep", "advised_at_cases": None} if shown_worse else {}
            comparisons.append(comparison.model_copy(update=kept))
            continue
        why, reason = held
        holds = interval_holds(comparison.bounded_interval, comparison.delta) and not could_pass
        equivalent = why != "lost" and holds and _shown_inside(family, comparison, one, rule)
        update: dict[str, object] = {
            "verdict": "equivalent" if equivalent else "not_separated",
            "within_margin": False,
            "held_back": why,
            "not_separated_reason": None if equivalent else reason,
            "interval": None,
            "interval_basis": None,
            "interval_level": None,
            "decided_at_cases": None,
            "decided_evidence": None,
        }
        if comparison.p_adjusted is not None:
            update |= {"p_raw": 1.0, "p_adjusted": 1.0}
        if comparison.advice is not None:
            # On the margin's own evidence alone, now that no call of better leads it.
            advice = "keep"
            if margined and holds and family.advice_bar is not None:
                advice = _advice_of(one, family.advice_bar, rule.points, "not_separated") or "keep"
            update |= {"advice": advice, "advised_at_cases": None}
        comparisons.append(comparison.model_copy(update=update))
    disclosure = _restarting(family.disclosure, [one for one in comparisons if one.p_adjusted is not None])
    return family.model_copy(update={"comparisons": comparisons, "disclosure": disclosure})


def _restarting(disclosure: str, deciding: Sequence[FamilyComparison]) -> str:
    """A family's disclosure, which invites its reader to add cases as often as they like, with what that cannot do where the
    cases of a comparison it is decided on disagree. One shown no worse than its margin all the same has nothing left to
    settle."""
    parted = sum(1 for one in deciding if one.held_back == "disagree" and one.verdict != "equivalent")
    if not parted or not disclosure.endswith(REREAD_SENTENCE):
        return disclosure
    head = disclosure.removesuffix(REREAD_SENTENCE)
    if parted == len(deciding):
        return f"{head}{RESTART_SENTENCE}"
    has, them = ("has", "it") if parted == 1 else ("have", "them")
    return (
        f"{head}{parted} of the arms {has} cases that disagree, which adding more cannot settle: read {them} in a new "
        f"comparison. {REREAD_SENTENCE}"
    )


def _with_luck(family: ComparisonFamily, tested: Sequence[_Tested]) -> ComparisonFamily:
    """``family``, a quick comparison's, called and held, with how often luck alone would bring each row's evidence as far
    (``FamilyComparison.bet_luck``): the one figure every word a page says of its change is chosen by, so it is 5% or less
    exactly where the row is called and its interval leaves zero out. A row the family decides holds it as its corrected p
    too.

    It is one over the strongest evidence the row has reached at any read for the way its change now points, times the
    comparisons read together (:func:`_reached`). Versions that behave alike ever reach a figure ``c`` at most ``1/c`` of the
    time, so it is a ceiling over every read. A call stands however the evidence moves after it, and so does its luck.
    Evidence for the other side is none for the change the page names: a version that lost its first cases and now leads by
    one has shown nothing of its lead.

    A row that can claim nothing has none, and so does every row of a question that leans toward one side on a score: that
    bet is called on the side the question asks about at another bar than its interval leaves zero out at, so no one
    figure could agree with both. Its luck is read once, over its cases as they stand
    (:mod:`~threetears.evals.analysis.comparison_luck`).
    """
    by_direction = any(one.direction is not None and _is_primary(one, family.primary or "") for one in tested)
    if family.lean is not None and not by_direction:
        return family
    size = max(1, family.family_size)
    comparisons = []
    for comparison, one in zip(family.comparisons, tested, strict=True):
        # An arm of that question its own bet cannot read is read by the one that leans.
        leaning = family.lean is not None and one.direction is None and _is_primary(one, family.primary or "")
        if one.bet_samples is None or comparison.p_raw is None or comparison.held_back is not None or leaning:
            comparisons.append(comparison)
            continue
        reached = _reached(one)
        luck = min(1.0, size / reached)
        update: dict[str, object] = {"bet_luck": luck}
        if one.both_ways is not None:
            alone = None if one.direction is None else direction_bet(*one.bet_samples)
            update["bet_luck_read"] = min(1.0, size / _reached(one._replace(both_ways=None, direction=alone)))
        if comparison.p_adjusted is not None:
            # The one figure its call rests on, whichever name a surface reads it by.
            update |= {"p_raw": min(1.0, 1.0 / reached), "p_adjusted": luck}
        comparisons.append(comparison.model_copy(update=update))
    return family.model_copy(update={"comparisons": comparisons})


def _reached(one: _Tested) -> float:
    """The strongest evidence a comparison's bet has held at any read that the arm is on the side of the control its change
    now points to, as its decision weighs it: at least 1, which is what a row that points neither way comes to. Where some
    trial's pass is unknown, the least its readings leave."""
    delta = one.comparison.delta
    if delta is None or abs(delta) <= INTERVAL_ROUNDING:
        return 1.0
    if one.direction is not None:
        return max(1.0, one.direction.reached(upward=delta > 0))
    held = [
        bet_reached(*reading.bet_samples, value_range=reading.value_range, upward=delta > 0)
        for reading in one.readings
        if reading.bet_samples is not None and reading.value_range is not None
    ]
    return max(1.0, min((most for most in held if most is not None), default=1.0))


def tested_together(family: ComparisonFamily, comparison: FamilyComparison) -> int:
    """How many times over a quick comparison's evidence has to reach a step before it counts as that step: the one count its
    word (:func:`~threetears.evals.analysis.style.evidence_grade`), its advice and a gate on strong evidence are read at, so
    evidence that is enough to switch is never called weak.

    Once for each comparison the family decides together: the arms where a question is asked, and with none every reading of
    every arm. A score's bet that leaned toward no side before its results, since nothing was asked of it by then, stakes half
    on each and is called on the two together (``FamilyComparison.bet_luck``), so one side's evidence counts at half: twice
    over. A yes/no reading's bet decides either side on its own.

    :param family: The comparison's family.
    :param comparison: The comparison.
    :return: The count, at least 1.
    """
    size = max(1, family.family_size)
    either_side = comparison.basis != "direction" and (family.lean is None or comparison.bet_luck is not None)
    return 2 * size if either_side else size


def _advised(family: ComparisonFamily, tested: Sequence[_Tested], rule: _AdviceRule) -> ComparisonFamily:
    """``family`` with its advice read beside its verdicts: on each contrast of the advised reading the bet read
    (:func:`_advice_of`), at the family's ``advice_bar``, the bar the switch's ease of undoing names
    (:data:`~threetears.evals.analysis.stats.ADVICE_BARS`) as many times over as the evidence's word is graded at
    (:func:`tested_together`; one bar for the family, the highest any of its arms asks), so the chance any arm that is not
    better is advised stays the bar's; where a lowering declared after the results was ignored, the disclosure says so
    (:data:`~threetears.evals.analysis.style.UNDO_LOWERING_IGNORED_SENTENCE`). Every other reading, and a family no bet
    read (an engine campaign's), is left with none."""
    if rule.reading is None:
        return family
    advised = {
        (one.comparison.contrast.variant_key, one.comparison.contrast.apparatus_class_id): one
        for one in tested
        if one.comparison.name == rule.reading
        and one.comparison.reading != "trial"
        and one.bet_samples is not None
        and one.value_range is not None
    }
    if not advised:
        return family
    bar = ADVICE_BARS[rule.undo] * max(tested_together(family, one.comparison) for one in advised.values())
    comparisons = []
    for comparison in family.comparisons:
        one = advised.get((comparison.contrast.variant_key, comparison.contrast.apparatus_class_id))
        if one is None or comparison.name != rule.reading or comparison.reading == "trial":
            comparisons.append(comparison)
            continue
        advice = _advice_of(one, bar, rule.points, comparison.verdict)
        since = _advised_since(one, bar) if advice == "switch" and rule.points is None else None
        comparisons.append(comparison.model_copy(update={"advice": advice, "advised_at_cases": since}))
    disclosure = family.disclosure
    if rule.ignored:
        # Said before the closing re-read sentence, which says the bet read the family (:func:`read_by_bet`).
        head = disclosure.removesuffix(REREAD_SENTENCE).rstrip() if disclosure else ""
        tail = f" {REREAD_SENTENCE}" if disclosure and disclosure.endswith(REREAD_SENTENCE) else ""
        disclosure = f"{head} {UNDO_LOWERING_IGNORED_SENTENCE}".strip() + tail
    return family.model_copy(update={"comparisons": comparisons, "advice_bar": bar, "disclosure": disclosure})


def question_margin(points: float, value_range: tuple[float, float]) -> float:
    """A question's margin in the units of a reading scored on ``value_range``: the declared points as that share of
    the range's width, so ``5`` is 0.05 of a 0 to 1 rate, 0.2 of a 1 to 5 score and 5 of a 0 to 100 one. A margin is
    declared in points of a 0-100 pass rate whatever its first grader scores on, and a point is one hundredth of what
    can be scored; read as a share of 1 on a wider scale it would ask for a difference no one declared.

    :param points: The margin as the aspect declares it (``Aspect.margin``).
    :param value_range: The reading's declared inclusive bounds.
    :return: The margin, in the reading's units.
    """
    low, high = exact_decimal(value_range[0]), exact_decimal(value_range[1])
    return float(exact_decimal(points) * (high - low) / 100)


def _advice_of(
    one: _Tested, bar: float, points: float | None, verdict: ComparisonVerdict
) -> Literal["switch", "keep"] | None:
    """The advice on a primary the bet read (:func:`~threetears.evals.analysis.stats.advice_path`), toward the contrast
    arm's better side: switch once its evidence has reached ``bar`` while it is still ahead (within the question's
    margin of ``points``, on the reading's own range: :func:`question_margin`); keep otherwise. None where the bet cannot
    read it.

    **A standing call leads it** (``verdict``), for every arm: called better switches, called worse keeps, so the advice
    never points against the proof or the gate. For one arm a call of better already holds its evidence past either bar (the
    tilted capital at 1/α, carried by the upward side, puts that side's evidence at 10 over its share, at least 11).

    **A question with a margin is answered by the margin** (owner ruling, 2026-12-24): a drop, called or not, is no reason to
    keep the control while the arm is no worse than the margin allows, so the margin's own evidence says so. Called
    better, an arm is no worse by any margin, and the advice switches. Called worse and not shown inside the margin, it
    fails its build, so the advice keeps the control however near that evidence is (:func:`_inside_its_margin`).

    On a yes/no reading asked with no margin it is read off the same evidence the decision is
    (:meth:`~threetears.evals.analysis.stats.DirectionBet.advises`); with one, off the mixture bet's, since "no worse than
    a margin" is a claim about the mean."""
    if verdict == "improved":
        return "switch"
    if points is None:
        if verdict == "regressed":
            return "keep"
        if one.direction is not None:
            return "switch" if one.direction.advises(bar, upward=one.comparison.higher_is_better) else "keep"
    if one.both_ways is not None:
        # Switching has to hold whatever the trials with an unknown pass did.
        each = [_advice_of(reading._replace(both_ways=None), bar, points, verdict) for reading in one.readings]
        return each[0] if len(set(each)) == 1 else "keep"
    if one.bet_samples is None or one.value_range is None:
        return None
    control, contrast = one.bet_samples
    # The arm's better side is the falling mean where lower is better: read with the arms' roles swapped.
    pair = (control, contrast) if one.comparison.higher_is_better else (contrast, control)
    margin = 0.0 if points is None else question_margin(points, one.value_range)
    path = advice_path(*pair, value_range=one.value_range, bar=bar, margin=margin)
    if not path:
        return None
    return "switch" if path[-1] else "keep"


def _advised_since(one: _Tested, bar: float) -> int | None:
    """The paired cases at which the evidence that the arm is better first reached ``bar``, the advice's; None where it never
    did, as on an arm called better by the other end of a hedge."""
    better = one.comparison.higher_is_better
    if one.direction is not None:
        held = one.direction.up if better else one.direction.down
        return next((count for count, evidence in enumerate(held, start=1) if evidence >= bar), None)
    reached = []
    for reading in one.readings:
        if reading.bet_samples is None or reading.value_range is None:
            return None
        control, contrast = reading.bet_samples
        path = advice_path(
            *((control, contrast) if better else (contrast, control)), value_range=reading.value_range, bar=bar
        )
        reached.append(path.index(True) + 1 if path and True in path else None)
    counts = [count for count in reached if count is not None]
    return max(counts) if len(counts) == len(reached) else None


def _inside_its_margin(family: ComparisonFamily, tested: Sequence[_Tested], rule: _AdviceRule) -> ComparisonFamily:
    """``family``, a quick comparison's, with what each row shows of the margin accepted on it held where every page and gate
    reads it, as a campaign's is: ``equivalent`` for one called neither better nor worse, and
    ``FamilyComparison.within_margin`` beside a call that it is worse. So the verdict, the print, the gate and the advice of
    a question with a margin are one reading of it, the test that margin has (:func:`_shown_inside`). A row called worse
    that is not inside fails its build, so it is advised to keep the control: less evidence advises a switch than shows a
    drop inside its margin, and a page must not advise what its build refuses.

    :param family: The family.
    :param tested: Its comparisons as they were tested, in its order.
    :param rule: The reading the question is decided on, and its margin.
    :return: It.
    """

    def marked(comparison: FamilyComparison, one: _Tested) -> FamilyComparison:
        if comparison.verdict not in ("regressed", "not_separated"):
            return comparison
        worse = comparison.verdict == "regressed"
        if not _shown_inside(family, comparison, one, rule):
            against = worse and comparison.advice == "switch"
            return comparison.model_copy(update={"advice": "keep"}) if against else comparison
        if worse:
            return comparison.model_copy(update={"within_margin": True})
        return comparison.model_copy(update={"verdict": "equivalent", "not_separated_reason": None})

    rows = zip(family.comparisons, tested, strict=True)
    return family.model_copy(update={"comparisons": [marked(comparison, one) for comparison, one in rows]})


def _shown_inside(family: ComparisonFamily, comparison: FamilyComparison, one: _Tested, rule: _AdviceRule) -> bool:
    """Whether a quick comparison's row is shown no worse than its margin: on the question's own reading, where the question
    allows a margin, by the interval that margin is read on, and only where no trial the setup lost could take it past
    (:func:`_past_its_margin`); on any other row by its measure's margin, where it declares one."""
    if rule.points is None or comparison.advice is None or one.value_range is None:
        held = comparison.equivalence_p_adjusted
        return held is not None and held < family.alpha
    if comparison.bounded_interval is None:
        return False
    low, high = comparison.bounded_interval
    behind = -low if comparison.higher_is_better else high
    return behind <= question_margin(rule.points, one.value_range) and _past_its_margin(one, rule) is None


#: What a quick comparison's family says of a row whose cases disagree.
_DISAGREE_SENTENCE = (
    "Where the change over all the cases lies outside what an earlier read ruled out, the cases disagree, and the arm is "
    "called neither."
)


def _primary_disclosure(
    primary: str,
    arms: int,
    n_untested: int,
    alpha: float,
    *,
    lean: Literal["better", "worse"] | None,
    redrawn: RedrawnCells = RedrawnCells(),
    uneven: int | None = None,
) -> str:
    """The sentence a writer quotes about a family decided on its primary (:func:`_primary_family`), closing on
    :data:`REREAD_SENTENCE` as every family the bet read does; a question set after the results says so
    (:data:`LATE_QUESTION_SENTENCE`). ``uneven`` is how many arms of a yes/no primary the direction bet could not read;
    None where it reads none of them."""
    across = f", corrected by Holm's method across its {arms} arms" if arms > 1 else ""
    # Each end's own share of the error: the bet's whole share on a side it leans to, half of it where it leans no way.
    an_end = alpha / arms if lean is not None else alpha / arms / 2
    level = format_number(100 * (1 - 2 * an_end))
    staked = (
        f"by a bet staked {format_number(100 * DECLARED_DIRECTION_SHARE)}% toward the {lean} side the question asks "
        "about and the rest the other way"
        if lean is not None
        else "by a bet staked evenly on both sides"
    )
    if uneven is None:
        sentence = (
            f"The question is decided on {primary} alone, at α={format_number(alpha)}{across}, {staked}: an arm is called "
            "where that bet's capital has reached 1/α, and its call says when. Every other reading is shown with its "
            f"estimate, its interval and its evidence, and decides nothing. Each interval is the even hedge's at {level}%: "
            f"every difference no read so far has ruled out, each end a {format_number(100 * (1 - an_end))}% bound on "
            f"its own side. {_DISAGREE_SENTENCE}"
        )
    else:
        bar = format_number(arms / alpha)
        each = f" ({format_number(1 / alpha)} for each of its {arms} arms)" if arms > 1 else ""
        sentence = (
            f"The question is decided on {primary} alone, by a bet on which way each case falls: an arm that bet reads is "
            f"called better or worse once its evidence has reached {bar}{each}, which at most {format_number(100 * alpha)}% "
            "of comparisons whose versions behave alike ever do, however often they are read, and its call says when. Every "
            "other reading is shown with its estimate, its interval and its evidence, and decides nothing. Each interval is "
            f"at {format_number(100 * (1 - alpha / arms))}%: every gap no read so far has ruled out, so it leaves zero out "
            f"exactly where the arm is called. {_DISAGREE_SENTENCE}"
        )
        if uneven:
            sentence += (
                f" {uneven} of the arms {'has' if uneven == 1 else 'have'} too different numbers of trials on some cases for "
                "that bet, so a stricter one that holds there reads "
                f"{'it' if uneven == 1 else 'them'}."
            )
    if lean is None:
        sentence += f" {LATE_QUESTION_SENTENCE if uneven is None else _LATE_YES_NO_QUESTION}"
    if n_untested:
        sentence += f" {n_untested} more could not be tested; each says why."
    if redrawn.any:
        sentence += f" {redrawn_sentence(*redrawn)}"
    return f"{sentence} {REREAD_SENTENCE}"


def _tuned_to(one: _Tested, level: float) -> _Tested:
    """``one``, its bounded test's p read again with its stakes tuned to ``level`` (:func:`_fixed_count_test`)."""
    control_sample, contrast_sample = one.samples
    separation = _fixed_count_test(
        control_sample,
        contrast_sample,
        paired=one.comparison.test == "paired",
        value_range=one.value_range,
        alpha=level,
    )
    both_ways = (
        None if one.both_ways is None else (_tuned_to(one.both_ways[0], level), _tuned_to(one.both_ways[1], level))
    )
    return one._replace(
        p_raw=separation.p,
        comparison=one.comparison.model_copy(update={"p_raw": separation.p}),
        both_ways=both_ways,
    )


def _corrected_family(
    aspect: str | None,
    axes: list[MeritAxis],
    tested: list[_Tested],
    *,
    looks: int | None = None,
    rereadable: bool = False,
    redrawn: RedrawnCells = RedrawnCells(),
    primary: str | None = None,
    lean: Literal["better", "worse"] | None = None,
    absent: int = 0,
) -> ComparisonFamily:
    """Correct one family's tests together, and read each comparison's verdict and interval off the result.

    **A quick-path comparison whose question is asked is decided on its primary alone** (``primary``, the question's
    first grader, where the bet read it): :func:`_primary_family`. Every other family is corrected as below.

    Every separation p and every equivalence p is Holm-adjusted as one family, capped at the separation
    count (:func:`~threetears.evals.analysis.stats.holm_adjust`'s ``max_true``): a comparison's two
    hypotheses — no difference, a difference of at least the margin — cannot both be true, so the family's
    error stays at α over every verdict it can reach. Each interval is at ``1 − α/m`` (Bonferroni over the
    ``m`` separations), which holds the family's intervals together at ``1 − α``.

    **A separation is read off its interval as well as its adjusted p** (#597): ``improved`` or ``regressed``
    needs the interval, where one exists, to exclude zero. Holm's later steps reject some comparisons whose
    interval still reaches zero, and a reader must never see a separation beside an interval that includes no
    change. The rule only removes Holm's rejections, so the family's error stays at α; a comparison it withholds
    says so (``not_separated_reason``). Where every case moved by one amount no t interval exists, and the interval
    is the bounded test's on the declared range, the test whose p was corrected (#597); with no range that comparison
    was never tested and is not in the family. Each comparison names the method its interval was drawn by
    (``interval_basis``).

    **A claim of no worse by more than a margin reads the bounded interval** (``bounded_interval``), the bounded
    test's on the declared range at the same level, valid at every n; the t interval is not. Read for non-inferiority
    on a pass rate's coarse per-case shares at the margin, it let a ``switch`` on a rate through up to 12% of
    the time against the 2.5% it states (``docs/measuring-soundly.md``), the failure a guardrail's ``held`` was moved
    off it for. A reading with no declared range has none.

    **A rate is drawn on its bounded interval** (:func:`_is_rate`): its ``interval`` is its ``bounded_interval``, and
    a separation needs that interval to exclude zero. A rate is read by one method everywhere: a campaign's reading of
    the pass rate and a floor are the bounded test's on the same per-case shares, so at a looser level either nests
    inside the contrast's, and the two part only by level, never by method. Its p is the bounded test's, as every
    reading on 0 to 1 is (:func:`_fixed_count_test`), read by the bet its interval is drawn by with its stakes tuned
    to the interval's level, so the interval excludes zero exactly where the p clears α/m; the interval rule only
    removes separations, so the family's error stays at α.

    :param aspect: The aspect whose question the family serves, or None for the family of an aspect asked no question.
    :param axes: The question's merit axes.
    :param tested: The family's comparisons, tested and uncorrected.
    **On a quick-path comparison** (``rereadable``) a comparison the mixture bet read (``bet_samples``) takes its p, its
    equivalence p and its interval from that bet, at the same ``1 − α/m``, so the interval excludes zero exactly where
    its raw p is at most ``α/m``. Holm stays the correction, and stays valid over every re-read as cases are added:
    each bet p is valid over all reads together, and a bet comparison's adjusted p is Holm's over the family with
    every p no bet read (a t reading of cost or latency) held at 1, so a t reading's p, which is valid at one read
    only, never lets a bet comparison step down. A true null read by the bet is then rejected at some read only where
    the first true null among the bet readings reached ``α/|true nulls|`` at that read, which over all reads together
    happens at most α of the time. The comparisons no bet read keep today's Holm-adjusted p's. A yes/no reading is called
    at one bar for every comparison, 20 for each in the family (:func:`_called_by_direction`), which only withholds what
    Holm would call.

    :param looks: The looks the plan in force allows: each verdict is then read at α/L
        (:func:`~threetears.evals.analysis.significance.looks_alpha`, the family's ``look_alpha``), so the error the
        family states (``alpha``) holds over every look the plan allows whose size was fixed before its data; over
        extends sized by the planner from the readings, only where
        :func:`~threetears.evals.analysis.significance.plan_kept` shows it (on the bounded test in the simulated
        setting, not on the t test). None reads at α.
    :param rereadable: Whether the aspect is a quick-path comparison, read again as cases are appended, so the comparisons the mixture bet read are
        corrected as above and the disclosure says what that lets a reader do (:data:`REREAD_SENTENCE`).
    :param absent: The comparisons the family counts that may claim nothing yet, or no longer, and are not in ``tested``:
        each is corrected for as one whose p's are 1.
    :return: The corrected family.
    """
    if primary is not None and rereadable and aspect is not None:
        return _primary_family(aspect, axes, tested, primary, lean=lean, redrawn=redrawn)
    planned = looks if looks is not None and looks > 1 else None
    alpha = looks_alpha(planned)
    family_size = absent + sum(1 for one in tested if one.p_raw is not None)
    # An engine reading on 0 to 1 is read again by its bounded test with its stakes tuned to the level each of the
    # family's intervals is read at, α/m (α/(L m) under a plan of L looks): the interval is that bet's inversion, so it
    # excludes zero exactly where this p clears α/m, and then Holm's adjusted p, at most m times it, clears α. A
    # contrast never reads not separated beside an interval that excludes zero.
    if family_size:
        tested = [_tuned_to(one, alpha / family_size) if one.tuned and one.p_raw is not None else one for one in tested]
    tested = [_in_every_reading(one) for one in tested]
    n_equivalence = sum(1 for one in tested if one.equivalence_p_raw is not None)
    raw = [p for one in tested for p in (one.p_raw, one.equivalence_p_raw) if p is not None]
    # Which raw p each one is: a bet's, or another test's. A bet comparison's adjusted p holds every other p at 1.
    by_bet = [
        one.bet_samples is not None for one in tested for p in (one.p_raw, one.equivalence_p_raw) if p is not None
    ]
    held = holm_adjust([*raw, *[1.0] * (2 * absent)], max_true=family_size)[: len(raw)] if raw else []
    bet_held = (
        holm_adjust([p if bet else 1.0 for p, bet in zip(raw, by_bet, strict=True)], max_true=family_size)
        if any(by_bet)
        else held
    )
    adjusted = iter([bet if on_bet else plain for plain, bet, on_bet in zip(held, bet_held, by_bet, strict=True)])
    interval_level = 1.0 - alpha / family_size if family_size else None
    comparisons = []
    for one in tested:
        comparison = one.comparison
        if one.p_raw is not None and interval_level is not None:
            p_adjusted = next(adjusted)
            equivalence_p_adjusted = next(adjusted) if one.equivalence_p_raw is not None else None
            if one.direction is not None:
                drawn = _drawn_by_its_bet(
                    one, bar=family_size / alpha, level=interval_level, margin_level=interval_level
                )
                called = _called_by_direction(one, one.direction, family_size, equivalence_p_adjusted)
                comparisons.append(comparison.model_copy(update={**_interval_fields(one, drawn), **called}))
                continue
            drawn = _drawn(one, interval_level)
            interval = drawn.shown
            # A rate's separation needs its bounded interval to exist and exclude zero, as well as its p.
            permits = interval_permits_separation(interval) and (interval is not None or not one.rate)
            verdict: ComparisonVerdict = "not_separated"
            point = None
            if p_adjusted < alpha and comparison.delta and permits:
                verdict = "improved" if (comparison.delta > 0) == comparison.higher_is_better else "regressed"
                if one.bet_samples is not None and one.p_raw is not None:
                    # At the bar its interval left zero out at, which it had to clear as well as Holm's.
                    point = _decision_point(one, 0.5, alpha / family_size)
                    if point is not None:
                        verdict = point[0]
                    elif one.both_ways is not None:
                        verdict = "not_separated"
            elif equivalence_p_adjusted is not None and equivalence_p_adjusted < alpha:
                verdict = "equivalent"
            # A p the interval withholds says why, or a reader sees a p under alpha beside "not separated" and no cause.
            withheld = verdict == "not_separated" and p_adjusted < alpha and bool(comparison.delta)
            comparison = comparison.model_copy(
                update={
                    "decided_at_cases": point[1] if point is not None else None,
                    "decided_evidence": point[2] if point is not None else None,
                    "not_separated_reason": (
                        (_held_open(one, interval_level) if verdict == "not_separated" else None)
                        or (
                            _interval_withholds(interval, rate=one.rate)
                            if withheld
                            else comparison.not_separated_reason
                        )
                    ),
                    "p_adjusted": p_adjusted,
                    "equivalence_p_adjusted": equivalence_p_adjusted,
                    "verdict": verdict,
                    **_interval_fields(one, drawn),
                }
            )
        comparisons.append(comparison)
    n_untested = sum(1 for comparison in comparisons if comparison.verdict == "untested")
    return ComparisonFamily(
        aspect=aspect,
        merit_axes=axes,
        correction="bonferroni"
        if family_size and all(one.direction is not None for one in tested if one.p_raw is not None)
        else "holm",
        # The level the plan is for: α over every look it allows, where each look's size was fixed before its data
        # (over planner-sized extends only where `plan_kept` shows it); each look reads at `look_alpha`.
        alpha=SIGNIFICANCE_ALPHA,
        look_alpha=alpha if planned is not None else None,
        family_size=family_size,
        n_equivalence_tests=n_equivalence,
        interval_level=interval_level,
        n_untested=n_untested,
        comparisons=comparisons,
        disclosure=_family_disclosure(
            family_size,
            n_untested,
            alpha,
            n_equivalence=n_equivalence,
            campaign_wide=aspect is None,
            looks=planned,
            rereadable=rereadable and any(one.bet_samples is not None for one in tested),
            redrawn=redrawn,
            by_direction=sum(1 for one in tested if one.direction is not None),
        ),
    )


class Undecided(NamedTuple):
    """One aspect's deciding comparisons, tested and with their margins read, before its campaign's rows are called
    together (:func:`called_together`): in the order of its family's ``comparisons``.

    :ivar tested: The comparisons, uncorrected.
    :ivar opening: What the aspect is decided on, as its family's disclosure opens.
    :ivar closing: Which declared primary readings no contrast carried, as it closes; empty where every one was.
    :ivar planned: The looks the plan in force allows; None where none is.
    :ivar taken: The looks taken, None where they were never recorded.
    :ivar redrawn: How many of its cells recorded no answer and ran again.
    :ivar each: How many readings decide each version here: those some comparison carried and the declared ones none did, or,
        while there is no comparison, what the declaration says.
    :ivar unfinished: The arms a run of which has trials to come, the control's among them.
    :ivar versions: The arms that count here, the control aside
        (:func:`~threetears.evals.analysis.bundle.counted.count_versions`).
    :ivar late: The arms called nothing here, having come late.
    :ivar after_results: Whether what it reads was chosen after its results
        (:func:`~threetears.evals.analysis.bundle.deciding.chosen_after_results`).
    :ivar open_ended: Whether a question asks it and its declaration does not name every reading that decides it, so one
        not read yet may bring more than ``each``.
    :ivar foreseen: How many readings the declaration says decide each version here, whatever some comparison carried.
    """

    tested: tuple[_Tested, ...]
    opening: str
    closing: str
    planned: int | None
    taken: int | None
    redrawn: RedrawnCells
    each: int
    unfinished: Collection[str] = frozenset()
    versions: tuple[str, ...] = ()
    late: Collection[str] = frozenset()
    after_results: bool = False
    open_ended: bool = False
    foreseen: int = 0

    @property
    def share(self) -> float:
        """The part of the 5% this read of the aspect may spend."""
        return read_share(self.planned, self.taken)

    def waits_on(self, one: _Tested) -> tuple[bool, bool]:
        """Whether a run of its control's, and one of its arm's, has not finished."""
        comparison = one.comparison
        return comparison.control.variant_key in self.unfinished, comparison.contrast.variant_key in self.unfinished

    def came_late(self, one: _Tested) -> bool:
        """Whether its arm came late, or its aspect did."""
        return one.comparison.contrast.variant_key in self.late

    @property
    def absent(self) -> int:
        """How many comparisons it counts that hold no result: not yet, or no longer."""
        carried = {version: set[tuple[str, str]]() for version in self.versions}
        for one in self.tested:
            if (held := carried.get(one.comparison.contrast.variant_key)) is not None:
                held.add(_decided_on(one.comparison))
        return sum(max(0, self.each - len(held)) for held in carried.values())


def _decided_on(comparison: FamilyComparison) -> tuple[str, str]:
    """Which deciding reading a comparison is on, the one check that is the pass counting as the pass."""
    return ("trial", TRIAL_PASS_NAME) if comparison.whole_pass else (comparison.reading, comparison.name)


def _read_alone(one: _Tested, edge: float, most: float) -> tuple[_Tested, Alone]:
    """Read a deciding comparison's own luck, by the test its values allow, before any other row is looked at.

    A yes/no reading over the same cases is read by the paired sign-flip
    (:func:`~threetears.evals.analysis.shown.by_sign_flip`). Any other keeps the test it has: the bounded test on 0 to 1,
    its stakes tuned to ``edge``, and the t test on a cost, a time or a score, which a few very large cases can mislead.

    :param one: The comparison.
    :param edge: The level a test that fixes its level in advance reads it at.
    :param most: The most luck any row of its read is called at.
    :return: The comparison as its luck read it, and its luck.
    """
    comparison = one.comparison
    if comparison.failed_left_out:
        return one, Alone(1.0, "failed", None)
    if one.yes_no:
        unknown = comparison.unknown_passes
        return one, by_sign_flip(
            one.samples,
            trials=comparison.case_observations if unknown is None else unknown.case_trials,
            both_ways=None if unknown is None else (unknown.at_worst, unknown.at_best),
            lost_open=one.lost() is not None,
            most=most,
        )
    one = _in_every_reading(_tuned_to(one, edge) if comparison.basis == "bounded" else one)
    luck = 1.0 if one.p_raw is None else one.p_raw
    return one, by_its_own_test(
        luck, [reading.samples for reading in one.readings], lost_open=one.lost() is not None, most=most
    )


#: Why a deciding row can claim nothing, as its reason says it.
_HELD_BACK: dict[HeldBack, str] = {
    "repeats": "the two sides average too different numbers of trials on some cases, so luck cannot be counted",
    "disagree": "the cases disagree: the earlier ones and the later ones show different changes",
}


#: How a comparison held for the trials the setup lost is settled: run again it finds its own runs and plays only the cases
#: added, so it is a new comparison that reads every case again (a new name, where its runs are kept).
_RUN_AGAIN = "fix why, and run it again as a new comparison to settle it"


def _lost_said(lost: LostTrials) -> str:
    """Why a row is held for the trials the setup lost, its sides named as a stored reason names them."""
    return lost_trials_said(
        "the control", "the arm", lost=(lost.control, lost.arm), uneven=lost.uneven, margined=lost.margined
    )


def _why_uncalled(
    one: _Tested, alone: Alone, call: Call, interval: tuple[float, float] | None, aspect: Undecided
) -> str | None:
    """Why a deciding row is called nothing, where there is more to say than that luck alone could give its gap."""
    comparison, unknown = one.comparison, one.comparison.unknown_passes
    if alone.held_back == "late":
        return LATE_COMPARISON
    if alone.held_back == "unfinished":
        return unfinished_said("the control", "the arm", waits_on=aspect.waits_on(one))
    if call.edge is None:
        return (
            f"look {aspect.taken} is past the {aspect.planned} its design planned, which spent all it may on calling a "
            "difference; ask the question again of a new campaign"
        )
    if alone.held_back == "lost" and (lost := one.lost()) is not None:
        return _lost_said(lost)
    if alone.held_back in _HELD_BACK:
        return _HELD_BACK[alone.held_back]
    if alone.held_back == "failed":
        return comparison.not_separated_reason
    if unknown is not None and (
        alone.held_back == "unread"
        or (alone.paired is not None and (luck_p(*one.samples, paired=True) or 1.0) <= call.edge)
        or (alone.paired is None and _held_open(one, 1.0 - call.edge) is not None)
    ):
        return unknown_passes_said(
            "the control",
            "the arm",
            unknown=(unknown.control, unknown.contrast),
            ran=(unknown.control_ran, unknown.contrast_ran),
            whole_pass=comparison.reading == "trial",
        )
    if call.shown and comparison.delta and not interval_permits_separation(interval):
        return _interval_withholds(interval, rate=one.rate)
    return comparison.not_separated_reason


def called_together(
    campaign: Sequence[tuple[ComparisonFamily | None, Undecided]], *, at_most: float | None
) -> list[ComparisonFamily | None]:
    """Call every row a campaign is decided on, over all its aspects, by the one rule
    (:mod:`~threetears.evals.analysis.shown`): each aspect's family with its rows' luck, their corrected figures, their
    intervals and their verdicts.

    **Every comparison the campaign counts is a row**, whether it holds a result or not
    (:mod:`~threetears.evals.analysis.bundle.counted`). One that holds none, that no test could read, or that a run with
    trials to come feeds, is a row with a luck of 1: it makes every other harder to call, and none is called of it. One
    that came late is no row, and is called nothing.

    What a margin reads on them is left as it stands, read again over the rows that may claim anything: a row called worse
    may be shown inside its margin too, by that claim's own test.

    :param campaign: Each aspect's family, with its margins read, None where its control holds no result yet, and its
        deciding comparisons, in the campaign's order. Every one of them: a family of one aspect of several is not the
        campaign's (:func:`called_nothing`).
    :param at_most: The most of campaigns whose versions behave alike that call anything
        (:func:`~threetears.evals.analysis.shown.called_at_most`); None where when some comparison came is not recorded.
    :return: The families, in order.
    """
    rows, read = _read_together([aspect for _, aspect in campaign])
    size = len(rows)
    families: list[ComparisonFamily | None] = []
    for place, (margins, aspect) in enumerate(campaign):
        if margins is None:
            families.append(None)
            continue
        step = step_edge(aspect.share, rows) if aspect.share else None
        # What a margin shows inside it pays for this look as a call does, or every look would have the whole 5% again.
        margin_alpha = SIGNIFICANCE_ALPHA * aspect.share
        family = _margins_over_the_rows(margins, aspect)
        comparisons = [
            held
            if (place, index) not in read
            else _called(held, *read[place, index], aspect, step=step, margin_alpha=margin_alpha)
            for index, held in enumerate(family.comparisons)
        ]
        families.append(
            family.model_copy(
                update={
                    "alpha": SIGNIFICANCE_ALPHA,
                    "look_alpha": SIGNIFICANCE_ALPHA * aspect.share if aspect.share < 1.0 else None,
                    "family_size": size,
                    "interval_level": 1.0 - step
                    if step is not None and any(one.p_adjusted is not None for one in comparisons)
                    else None,
                    "bounded_level": family.interval_level,
                    "comparisons": comparisons,
                    "disclosure": _campaign_disclosure(aspect, comparisons, size=size, step=step, at_most=at_most),
                }
            )
        )
    return families


def _read_together(
    aspects: Sequence[Undecided],
) -> tuple[list[Row], dict[tuple[int, int], tuple[_Tested, Alone, Call]]]:
    """Every deciding comparison of ``aspects`` read alone, then called with the rest.

    :param aspects: Each aspect's deciding comparisons, or each part of one arm's set-up read against another.
    :return: The rows they are called over, and each comparison that holds a figure by its aspect's place and its own: as
        its luck read it, its own luck, and what it comes to.
    """
    size = sum(aspect.absent + sum(1 for one in aspect.tested if not aspect.came_late(one)) for aspect in aspects)
    counted: list[tuple[int, int]] = []
    rows: list[Row] = []
    read: dict[tuple[int, int], tuple[_Tested, Alone]] = {}
    for place, aspect in enumerate(aspects):
        for index, one in enumerate(aspect.tested):
            luck = 1.0
            tuned = False
            if one.p_raw is not None:
                edge = tuned_edge(aspect.share or 1.0, max(1, size))
                one, alone = _read_alone(one, edge, SIGNIFICANCE_ALPHA * aspect.share)
                if aspect.came_late(one):
                    alone = alone._replace(held_back="late")
                elif any(aspect.waits_on(one)):
                    alone = Alone(1.0, "unfinished", alone.paired)
                read[place, index] = one, alone
                luck, tuned = alone.luck, alone.paired is None and one.comparison.basis == "bounded"
            if not aspect.came_late(one):
                counted.append((place, index))
                rows.append(Row(luck, aspect.share, tuned=tuned))
        rows += [Row(1.0, aspect.share)] * aspect.absent
        counted += [(place, -1)] * aspect.absent
    calls = dict(zip(counted, call_rows(rows), strict=True))
    return rows, {at: (*alone, calls.get(at, Call(1.0, False, None))) for at, alone in read.items()}


def _margin_parts(planned: int | None, taken: int | None) -> int | None:
    """How many looks what a campaign's margins read shares its error with: those this one allows for
    (:func:`~threetears.evals.analysis.significance.look_parts`), so an interval drawn against a margin is at the level its
    claim is read at. Past the last look planned nothing is claimed, and the interval stays at the plan's."""
    return look_parts(planned, taken) or planned


def _margins_over_the_rows(family: ComparisonFamily, aspect: Undecided) -> ComparisonFamily:
    """An aspect's family with what its margins read corrected over every row it counts, as its calls are: a comparison
    that waits for a run, or came late, claims no equivalence, and one with no result counts against the rest.

    :param family: The family, corrected over the comparisons that hold a result.
    :param aspect: Its deciding comparisons.
    :return: It, unchanged where every row holds a result nothing is held back of.
    """
    open_ = [not aspect.came_late(one) and not any(aspect.waits_on(one)) for one in aspect.tested]
    rows = aspect.absent + sum(1 for one in aspect.tested if not aspect.came_late(one))
    if all(open_) and rows == family.family_size:
        return family
    kept = [one for one, claims in zip(aspect.tested, open_, strict=True) if claims]
    standing = sum(1 for one in kept if one.p_raw is not None)
    read = _corrected_family(
        family.aspect,
        family.merit_axes,
        kept,
        looks=_margin_parts(aspect.planned, aspect.taken),
        redrawn=aspect.redrawn,
        absent=rows - standing,
    )
    again = iter(read.comparisons)
    return family.model_copy(
        update={
            "interval_level": read.interval_level,
            "comparisons": [
                next(again) if claims else held.model_copy(update={"equivalence_p_adjusted": None})
                for held, claims in zip(family.comparisons, open_, strict=True)
            ],
        }
    )


def _called(
    held: FamilyComparison,
    one: _Tested,
    read: Alone,
    call: Call,
    aspect: Undecided,
    *,
    step: float | None,
    margin_alpha: float,
) -> FamilyComparison:
    """One deciding comparison as its campaign calls it.

    :param held: The comparison with its margin read, as its aspect's family holds it.
    :param one: The comparison as its luck read it.
    :param read: Its own luck.
    :param call: What it comes to over the campaign's rows.
    :param aspect: Its aspect's deciding comparisons.
    :param step: The level the aspect's rows are read at where their test does not fix its own.
    :param margin_alpha: The level its equivalence is read at.
    """
    interval: tuple[float, float] | None = None
    basis: Literal["t", "bounded", "sign_flip"] | None = None
    waits = read.held_back in ("late", "unfinished")
    if call.edge is not None and read.held_back not in ("repeats", "lost", "failed", "late", "unfinished"):
        if read.paired is not None:
            interval, basis = flip_interval(read.paired, call.edge), "sign_flip"
        else:
            drawn = _drawn(one, 1.0 - call.edge)
            interval, basis = drawn.shown, "bounded" if drawn.on_bounded else "t"
    verdict: ComparisonVerdict = "not_separated"
    if call.shown and held.delta and interval_permits_separation(interval):
        verdict = "improved" if (held.delta > 0) == held.higher_is_better else "regressed"
    elif held.equivalence_p_adjusted is not None and held.equivalence_p_adjusted < margin_alpha:
        verdict = "equivalent"
    return held.model_copy(
        update={
            "basis": "sign_flip" if read.paired is not None else held.basis,
            "p_raw": read.luck,
            "p_adjusted": None if waits else call.figure,
            "interval": interval,
            "interval_basis": basis if interval is not None else None,
            "interval_level": None if interval is None or call.edge is None or call.edge == step else 1.0 - call.edge,
            "held_back": read.held_back,
            "verdict": verdict,
            "not_separated_reason": _why_uncalled(one, read, call, interval, aspect)
            if verdict == "not_separated"
            else None,
        }
    )


#: Why an aspect of several assembled on its own calls nothing.
_CAMPAIGN_ELSEWHERE = (
    "this aspect was read on its own, and its campaign calls every aspect's rows together, so nothing is called here"
)


def called_nothing(family: ComparisonFamily) -> ComparisonFamily:
    """One aspect's family where the campaign's other aspects were not read: a campaign is decided on every aspect's rows
    together, so no row of it is called and each says why.

    :param family: The aspect's family, with its margins read.
    :return: It, calling nothing better or worse.
    """
    comparisons = [
        comparison
        if comparison.p_raw is None
        else comparison.model_copy(update={**_uncalled(_CAMPAIGN_ELSEWHERE), "interval": None, "interval_basis": None})
        for comparison in family.comparisons
    ]
    return family.model_copy(
        update={
            "look_alpha": None,
            "family_size": 0,
            "interval_level": None,
            "bounded_level": family.interval_level,
            "comparisons": comparisons,
            "disclosure": f"{_CAMPAIGN_ELSEWHERE[:1].upper()}{_CAMPAIGN_ELSEWHERE[1:]}.",
        }
    )


def _campaign_disclosure(
    aspect: Undecided,
    comparisons: Sequence[FamilyComparison],
    *,
    size: int,
    step: float | None,
    at_most: float | None,
) -> str:
    """The sentence a writer quotes about one aspect's part of its campaign's family, composed from what it holds.

    :param aspect: The aspect's deciding comparisons.
    :param comparisons: The same, called.
    :param size: The rows of the campaign's family.
    :param step: The level the aspect's rows are read at; None past the last look planned.
    :param at_most: As :func:`called_together` takes it.
    """
    late = sum(1 for comparison in comparisons if comparison.held_back == "late")
    waiting = sum(1 for comparison in comparisons if comparison.held_back == "unfinished")
    untested = sum(1 for comparison in comparisons if comparison.p_raw is None)
    here = aspect.absent + sum(1 for one in aspect.tested if not aspect.came_late(one))
    percent = format_number(100 * (at_most or SIGNIFICANCE_ALPHA))
    more = at_most is not None and at_most > SIGNIFICANCE_ALPHA
    if len(comparisons) == untested + late:
        said = "No comparison this aspect is decided on carried a p, so it calls no difference."
    else:
        said = (
            f"The campaign is decided on {size} comparison{'s' if size != 1 else ''}, corrected together by Holm's "
            f"method{'' if here == size else f', {here} of them here'}: one is called better or worse only where luck "
            f"alone would give a gap this big{' on any of them' if size > 1 else ''} in at most {percent}% of campaigns "
            f"whose versions behave alike{f', which is not shown to hold: {ADDITIONS_UNTIMED}' if at_most is None else ''}."
            f"{f' {COUNTED_SINCE}' if more else ''}{f' {AFTER_THE_RESULTS}' if aspect.after_results else ''} "
            f"{_read_said(aspect, f'{"the" if more else "that"} {format_number(100 * SIGNIFICANCE_ALPHA)}%')}"
        )
        if step is not None:
            said += (
                f" Each interval is read on its own, at {format_number(100 * (1 - step))}% unless it states another "
                "level: every difference its row's test does not reject there, so it leaves out zero exactly where the "
                "row is called."
            )
    if absent := aspect.absent:
        said += (
            f" {absent} of them hold{'s' if absent == 1 else ''} no result: the campaign named or launched "
            f"{'it' if absent == 1 else 'them'}, so {'it counts' if absent == 1 else 'they count'} all the same, and no call "
            "made now is lost when one arrives."
        )
    if waiting:
        said += (
            f" {waiting} wait{'s' if waiting == 1 else ''} for a run that has not finished, and "
            f"{'is' if waiting == 1 else 'are'} called nothing until it has."
        )
    if late:
        said += (
            f" {late} more came after the campaign's first comparison could be read: "
            f"{'it is' if late == 1 else 'they are'} called nothing, and not counted."
        )
    if equivalence := sum(1 for comparison in comparisons if comparison.equivalence_p_adjusted is not None):
        said += (
            f" {equivalence} equivalence test{'s' if equivalence != 1 else ''} against a declared margin "
            f"{'are' if equivalence != 1 else 'is'} corrected apart, over this aspect alone."
        )
    if untested:
        said += f" {untested} more could not be tested; each says why."
    if aspect.redrawn.any:
        said += f" {redrawn_sentence(*aspect.redrawn)}"
    return f"{aspect.opening} {said}{aspect.closing}"


def _read_said(aspect: Undecided, level: str) -> str:
    """How many times an aspect's rows have been read, and what part of ``level`` this read may spend."""
    read = aspect.taken or 1
    if aspect.planned:
        if not aspect.share:
            looks = "one look" if aspect.planned == 1 else f"{aspect.planned} looks"
            return f"Its design planned {looks} and this is look {read}, so {level} is spent."
        if aspect.planned == 1:
            return f"Its design planned one look, this one, which may spend all of {level}."
        return (
            f"This is look {read} of the {aspect.planned} its design planned, each of which may spend an even share of "
            f"{level}."
        )
    part = "half" if read == 1 else f"one part in {read * (read + 1)}"
    return (
        f"Its design plans no number of looks, so this one, look {read}, may spend {part} of {level} and leaves the "
        "rest to later ones."
    )


def _first_grader(declared: AspectDeclaration | None, catalog: Mapping[str, MetricDescriptor]) -> str | None:
    """The reading of the first grader an eval lists (the design's ``measure_order``, which it files in that order), by
    the name its comparisons carry (:func:`~threetears.evals.analysis.bundle.trials.listed_readings`); None where no
    order is filed."""
    return next(iter(listed_readings(declared.design.measure_order, catalog)), None) if declared is not None else None


def _question_primary(declared: AspectDeclaration | None, catalog: Mapping[str, MetricDescriptor]) -> str | None:
    """The reading a quick comparison's asked question is decided on: its first grader's (:func:`_first_grader`); None
    where no question is asked or no order is filed."""
    return _first_grader(declared, catalog) if declared is not None and asks_a_question(declared) else None


def _question_lean(
    declared: AspectDeclaration | None, first_result_at: str | None
) -> Literal["better", "worse"] | None:
    """The side an asked question leans its bet toward: ``worse`` for one with a margin (a gate: is the arm no worse),
    ``better`` otherwise; None, the even hedge, where no question is asked or the question, its control, its margin or
    what its pass is made of was set after the aspect's first result
    (:func:`~threetears.evals.analysis.bundle.schema.late_criteria`): a lean chosen once the readings were visible could
    point at whichever arm leads."""
    if declared is None or not asks_a_question(declared):
        return None
    late = {criterion.criterion for criterion in late_criteria(declared, first_result_at)}
    if late & {"aspect", "control", "margin", "pass_rule"}:
        return None
    return "worse" if declared.margin is not None else "better"


def _question_advice(declared: AspectDeclaration | None, catalog: Mapping[str, MetricDescriptor]) -> _AdviceRule:
    """How a quick-path comparison reads its advice (:class:`_AdviceRule`): on its first grader's reading
    (:func:`_first_grader`, which the first line leads on), asked or not; at ``hard`` wherever the aspect declares
    it, whenever it did (a bar raised after the results can only make the advice say switch less often, so it is
    honoured); with the lowering its aspect records as ignored (``undo_ignored``: a declaration after the results that
    would have lowered an earlier ``hard``, which the aspect keeps); and an asked question's margin, in the points it
    is declared in."""
    reading = _first_grader(declared, catalog)
    if declared is None or reading is None:
        return _AdviceRule()
    asked = asks_a_question(declared)
    points = declared.margin if asked else None
    undo: Literal["easy", "hard"] = "hard" if declared.undo == "hard" else "easy"
    return _AdviceRule(reading=reading, undo=undo, ignored=declared.undo_ignored is not None, points=points)


def _one_check(members: Iterable[ResultView], standard: PassStandard) -> tuple[ComparisonReading, str] | None:
    """The one check a trial's pass is made of, as the family reads it (a classifier's label by its accuracy, which reads
    the label's matches one for one); None where a pass is made of more, or of nothing.

    Where the aspect declares its pass checks, the declaration answers: its one name, whatever else the trials are graded
    on. Where it declares none, the pass is every check, so ``members`` answer: the one check each of them is graded on,
    and None where any is graded on anything beside or instead of it (another check, a judged dimension or a judge).

    Read off what each trial is graded on, as :func:`~threetears.evals.kernel.scoring.trial_verdict` reads it, never off
    how any trial came out: whether the overall pass rate is that check is settled before an outcome is seen, so reading
    the two once never picks a family by the data it then tests.
    """
    if standard.pass_checks:
        if len(standard.pass_checks) > 1:
            return None
        (declared,) = standard.pass_checks
        if declared == MATCH_MEASURE:
            return "measure", ACCURACY_MEASURE
        if goal_check_measure(declared) in standard.catalog:
            return "measure", goal_check_measure(declared)
        return ("measure" if declared in standard.catalog else "judged"), declared
    names: set[str] = set()
    for result in members:
        if (
            result.judge_model is not None
            or capability_scores(result)
            or set(result.judge_cannot_tell) - set(result.judge_cannot_tell_boundary)
        ):
            return None
        names.update(goal_check_measure(check.expression) for check in result.goal_state_outcomes)
        names.update(
            name
            for name in result.host_measures
            if name == MATCH_MEASURE or ((descriptor := standard.catalog.get(name)) is not None and descriptor.is_check)
        )
        if len(names) > 1:
            return None
    if not names:
        return None
    (name,) = names
    return "measure", ACCURACY_MEASURE if name == MATCH_MEASURE else name


def _read_as_its_kind(
    one: _Tested,
    sides: tuple[_CellReads, _CellReads],
    *,
    whole_pass: bool,
    catalog: Mapping[str, MetricDescriptor],
    measures_judged: Sequence[JudgedMeasure],
) -> _Tested:
    """A tested comparison with what its reading is known to be: a rate, a yes or no per trial the paired sign-flip may
    read, and each side's trials on it, those the setup lost among them.

    :param one: The comparison.
    :param sides: What the control's cell and the arm's read.
    :param whole_pass: Whether it is the one check a pass is made of, which the pass's own trials then read: it is one
        hypothesis.
    """
    comparison = one.comparison
    reading: tuple[ComparisonReading, str] = (comparison.reading, comparison.name)
    ranges = {judged.name: judged.value_range for judged in measures_judged if judged.value_range is not None}
    # A case's share of its claims or its units is a score on 0 to 1, never a share of its trials that passed.
    scored = any(
        judged.name == comparison.name and (judged.instrument is not None or judged.unit_dim is not None)
        for judged in measures_judged
    )
    rate = _is_rate(reading, catalog, ranges)
    yes_no = rate and not (reading[0] == "judged" and scored)
    held_by: tuple[ComparisonReading, str] = ("trial", TRIAL_PASS_NAME) if whole_pass else reading
    return one._replace(
        comparison=comparison.model_copy(update={"whole_pass": whole_pass}),
        rate=rate,
        yes_no=yes_no and comparison.test == "paired",
        sides=(_side_trials(sides[0].yes_or_no(held_by)), _side_trials(sides[1].yes_or_no(held_by)))
        if yes_no
        else None,
    )


def _repeats_a_reading(
    check: tuple[ComparisonReading, str] | None,
    readings: Mapping[tuple[ComparisonReading, str], bool],
    pair: tuple[Mapping[tuple[ComparisonReading, str], Mapping[str, float]], ...],
    sides: tuple[Mapping[str, float], Mapping[str, float]],
    range_of: Callable[[tuple[ComparisonReading, str]], tuple[float, float] | None],
) -> bool:
    """Whether the overall pass rate of a pair is a reading the family already tests: the pair's one ``check``
    (:func:`_one_check`), in the family, higher better, on the pass rate's range, and holding exactly the pass rate's
    per-case values on both sides. A pass of one check holds a trial exactly where the check does, so its pass rate
    is that check case for case: tested again it would be one hypothesis counted twice, which halves the level of each
    under Holm. Where a pass is made of anything else, or a trial was lost or failed with no check recorded, the
    two differ and both are read.

    :param check: The one check both cells' passes are made of, as the family reads it, or None.
    :param readings: The family's readings, each with its better direction.
    :param pair: The control's and the contrast's per-case values, by reading.
    :param sides: The pass rate's per-case values, the control's and the contrast's.
    :param range_of: The range each reading's per-case values lie on.
    """
    if check is None:
        return False
    return (
        readings.get(check) is True
        and range_of(check) == _TRIAL_PASS_RANGE
        and all(by_reading.get(check) == side for by_reading, side in zip(pair, sides, strict=True))
    )


def _same_trials(reading: tuple[ComparisonReading, str], pair: tuple[_CellReads, _CellReads]) -> bool:
    """Whether a reading whose every case holds the pass rate's value was read on the pass rate's trials too: as many of
    each case, with as many of it unread."""
    passed: tuple[ComparisonReading, str] = ("trial", TRIAL_PASS_NAME)
    return all(
        cell.observed.get(reading, {}) == cell.observed.get(passed, {})
        and (cell.counts[reading].unknown if reading in cell.counts else {}) == cell.passes.unknown
        for cell in pair
    )


class _CellReads(NamedTuple):
    """What one cell reads on every reading a comparison could hold of it.

    :ivar values: Its per-case values, the overall pass rate's among them.
    :ivar observed: How many observations each is the mean of.
    :ivar counts: Its trials as counts: the pass rate's always, and every other reading's that some cell read with this
        one leaves a trial unread on (:func:`unread_by_case`) and whose scale has two ends (:func:`unread_ends`).
    :ivar left_out: The trials it was not read on each reading of that declares no range, by case: nothing bounds them.
    :ivar failed_left_out: How many of those its candidate failed, on each such reading but a turn's time or spend, which
        a failed trial has or has not and never hides.
    :ivar lost: The trials the setup lost, by each reading their case was read on.
    :ivar recorded: Its trials that stand as they are recorded: every one, but on a quick comparison those that run again
        when it is continued, which are still to come.
    """

    values: dict[tuple[ComparisonReading, str], dict[str, float]]
    observed: dict[tuple[ComparisonReading, str], dict[str, int]]
    counts: dict[tuple[ComparisonReading, str], ReadingCounts]
    left_out: dict[tuple[ComparisonReading, str], dict[str, int]]
    failed_left_out: dict[tuple[ComparisonReading, str], int]
    lost: Mapping[tuple[Literal["measure", "judged"], str], int]
    recorded: int

    @property
    def passes(self) -> ReadingCounts:
        """Its trials on the pass."""
        return self.counts[("trial", TRIAL_PASS_NAME)]

    def yes_or_no(self, reading: tuple[ComparisonReading, str]) -> ReadingCounts:
        """Its trials on a yes/no reading: the pass's own, or how many held a check of how many read, with the trials not
        read on it and those the setup lost among the ones it ran."""
        if reading[0] == "trial":
            return self.passes._replace(ran=self.recorded)
        observed = self.observed.get(reading, {})
        graded = {
            case: (value * observed[case], observed[case]) for case, value in self.values.get(reading, {}).items()
        }
        counts = self.counts.get(reading)
        unread = counts.unknown if counts is not None else {}
        lost = self.lost.get((reading[0], reading[1]), 0)
        return ReadingCounts(graded, unread, sum(observed.values()) + sum(unread.values()) + lost)


def _cells_read(
    results_by_cell: Mapping[CellKey, list[ResultView]],
    judged_rows: dict[str, list[ScoreRecord]],
    *,
    catalog: Mapping[str, MetricDescriptor],
    measures_judged: Sequence[JudgedMeasure],
    standard: PassStandard,
    profile: HostProfile,
    continued: bool = False,
) -> dict[CellKey, _CellReads]:
    """Every cell of an aspect read on everything a comparison could hold of it, its unread trials with it: the one
    reading the contrasts, the guardrails, the A/A check and an uncontrolled aspect's cells are all built from.
    ``continued`` is whether continuing the comparison runs a trial again that holds no answer
    (:func:`~threetears.evals.kernel.result_condition.runs_again`), as a quick one does: such a trial is not lost yet."""
    projected = projected_readings(row for rows in judged_rows.values() for row in rows)
    unread = {
        key: unread_by_case(members, judged_rows, standard.case_readings, projected, catalog)
        for key, members in results_by_cell.items()
    }
    known = sorted(
        reading
        for reading in {reading for by_reading in unread.values() for reading in by_reading}
        if reading[0] == "judged" or reading[1] in catalog
    )
    ends = {
        reading: found for reading in known if (found := unread_ends(reading, catalog, measures_judged)) is not None
    }
    unbounded = [reading for reading in known if reading_range(reading, catalog, measures_judged) is None]
    hidden = [reading for reading in unbounded if reading[0] == "judged" or not reads_turns(catalog[reading[1]])]
    read: dict[CellKey, _CellReads] = {}
    for key, members in results_by_cell.items():
        by_reading, counted, totals = _per_case(members, judged_rows, profile=profile, totalled=ends)
        passes = _trial_pass_counts(members, standard)
        counts: dict[tuple[ComparisonReading, str], ReadingCounts] = {
            reading: ReadingCounts(
                {case: (total, counted[reading][case]) for case, total in totals.get(reading, {}).items()},
                dict(unread[key].get(reading, {})),
                len(members),
                found,
            )
            for reading, found in ends.items()
        }
        passed: tuple[ComparisonReading, str] = ("trial", TRIAL_PASS_NAME)
        values: dict[tuple[ComparisonReading, str], dict[str, float]] = dict(by_reading.items())
        observed: dict[tuple[ComparisonReading, str], dict[str, int]] = dict(counted.items())
        values[passed] = passes.shares()
        observed[passed] = {case: usable for case, (_, usable) in passes.graded.items()}
        failed = failed_by_case(members, judged_rows, standard.case_readings, projected, catalog) if hidden else {}
        recorded = [one for one in members if not runs_again(one)] if continued else members
        read[key] = _CellReads(
            values,
            observed,
            {**counts, passed: passes},
            {reading: unread[key][reading] for reading in unbounded if reading in unread[key]},
            {reading: sum(failed[reading].values()) for reading in hidden if reading in failed},
            lost_by_reading(recorded, standard.case_readings),
            len(recorded),
        )
    return read


def _counts_on(
    reading: tuple[ComparisonReading, str],
    sides: tuple[Sequence[ResultView], Sequence[ResultView]],
    pair: tuple[_CellReads, _CellReads],
    readings: Mapping[tuple[ComparisonReading, str], bool],
    range_of: Callable[[tuple[ComparisonReading, str]], tuple[float, float] | None],
    standard: PassStandard,
) -> tuple[ReadingCounts, ReadingCounts] | None:
    """A pair's trials on ``reading`` as counts, where some were not read on it; None where every one was, or where
    nothing bounds what they would have read. The one check that is the pass case for case carries the pass's own, since
    it is the one hypothesis both are."""
    passes = pair[0].passes, pair[1].passes
    if _on_the_pass(reading, sides, passes, (pair[0].values, pair[1].values), readings, range_of, standard):
        return passes
    ours, theirs = pair[0].counts.get(reading), pair[1].counts.get(reading)
    return None if ours is None or theirs is None or not (ours.unknown or theirs.unknown) else (ours, theirs)


def _left_out_on(reading: tuple[ComparisonReading, str], pair: tuple[_CellReads, _CellReads]) -> tuple[int, int] | None:
    """A pair's trials that were not read on a reading declaring no range, the control's and the arm's; None where every
    one was, and where a range bounds them (:func:`_counts_on`)."""
    ours, theirs = (sum(side.left_out.get(reading, {}).values()) for side in pair)
    return (ours, theirs) if ours or theirs else None


def _on_the_pass(
    reading: tuple[ComparisonReading, str],
    sides: tuple[Sequence[ResultView], Sequence[ResultView]],
    counts: tuple[ReadingCounts, ReadingCounts],
    pair: tuple[Mapping[tuple[ComparisonReading, str], Mapping[str, float]], ...],
    readings: Mapping[tuple[ComparisonReading, str], bool],
    range_of: Callable[[tuple[ComparisonReading, str]], tuple[float, float] | None],
    standard: PassStandard,
) -> bool:
    """Whether a pair's comparison on ``reading`` is one on the pass, with some trial's pass unknown: the overall pass
    rate, or the one check that is the pass case for case (:func:`_repeats_a_reading`), which stands for it."""
    if not (counts[0].unknown or counts[1].unknown):
        return False
    if reading[0] == "trial":
        return True
    check = _one_check([*sides[0], *sides[1]], standard)
    return check == reading and _repeats_a_reading(
        check, readings, pair, (counts[0].shares(), counts[1].shares()), range_of
    )


def multiple_comparisons(
    aspect: str,
    declared: AspectDeclaration | None,
    realized: RealizedDesign,
    results_by_cell: dict[CellKey, list[ResultView]],
    records: list[ScoreRecord],
    *,
    catalog: dict[str, MetricDescriptor],
    measures_judged: list[JudgedMeasure],
    observations: MechanismObservations,
    served: ServedModels,
    profile: HostProfile,
    run_margins: Mapping[str, float] | None = None,
    contended: Collection[CellKey] = frozenset(),
    rigs: Mapping[str, str] | None = None,
    standard: PassStandard,
    planned_looks: int | None = None,
    taken_looks: int | None = None,
    reread_order: Mapping[str, int] | None = None,
    redrawn: RedrawnCells = RedrawnCells(),
    first_result_at: str | None = None,
    deciding: DecidedOn,
    unfinished: Collection[str] = frozenset(),
    unrun: Mapping[CellKey, Mapping[str, int]] | None = None,
) -> tuple[MultipleComparisons, GuardrailReadings, list[FloorContrast], Undecided | None]:
    """Test each contrast against the control on the readings the aspect is decided on, show every other as a lead,
    decide every guardrail, and carry what the floors read.

    The aspect's family is each contrast cell against the control cell under the same rig (a contrast across rigs
    differs by its instrument too, so it is not this test), on each reading the aspect is decided on (``deciding``,
    :func:`~threetears.evals.analysis.bundle.deciding.what_decides`). An arm whose runs were answered by more than one candidate model holds a cell per answering model
    (:func:`~threetears.evals.analysis.cells.split_on_served_model`), and each is a contrast of its own against the
    control under that rig: no comparison pools two answering models. The family is corrected by Holm's method over the
    comparisons that carried a p, and each verdict is read off its adjusted p, so a family of ten cannot hand the
    writer a chance "difference" as a finding.

    The guardrails are read over the same pairs and the same per-case values, and kept out of every
    family: each is decided on its own (:func:`_guardrails`), so no capability gain can offset one.

    **Every other reading the question asks about is a lead** (``MultipleComparisons.exploratory``,
    :func:`_lead_family`), and with no question asked every other reading on a merit axis: its own figures and its own
    luck, no correction and no verdict (owner ruling, 2026-12-24). No verdict, gate or call reads one.

    **The overall pass rate is a reading of every aspect.** Each case's value is the share of its usable trials that
    passed (:func:`_trial_pass_counts`), tested and bounded as a check's pass rate is, on its 0-1 range. Where a pass is
    made of one check alone (the one a design declares, or the one every trial of a pair is graded on), the pass rate is
    that check case for case: the two are one hypothesis, the check carries it (``FamilyComparison.whole_pass``) and
    decides wherever the pass rate would, and the pass rate is not tested again on that pair
    (:func:`_repeats_a_reading`). So it is on a quick comparison where every trial passed exactly where the reading its
    question is decided on did, or, asked nothing, where one of its readings did.

    **A quick comparison** (``reread_order``) is decided on its first grader alone (:func:`_primary_family`), or, asked
    nothing, on every reading corrected as one family; it holds no leads apart.

    **A measure with no better end is compared too, apart from every family** (:class:`DescriptiveContrast`): how often
    an arm checks a fact can be what explains a difference that was tested, so each arm's figure is held case by case
    against the control's, with no verdict, no p and no part in any correction, gate, floor or call.

    **The floors read their own values, whatever the family compares** (:class:`FloorContrast`): each arm against the
    control under each rig, on the overall pass rate and on the cost per reply, per case, so a floor's interval, read
    at its own level, never depends on which readings the question asked about.

    :param aspect: The aspect's label, which keys its question's family.
    :param declared: What the campaign declared, as the aspect reads it: its question, its merit axes and its
        margin. A question asked after the first run builds its family as one asked before it.
    :param realized: The derived design, for the control arm.
    :param results_by_cell: Each cell's results.
    :param records: The assembly's score projection rows, where judged scores live.
    :param catalog: The bundle's measure catalog — direction and axis per measure.
    :param measures_judged: The bundle's judged measures.
    :param observations: The campaign's mechanism observations, read for each contrast between two models.
    :param served: Which model answered each result's candidate calls, read for every contrast.
    :param profile: The host whose vocabulary this reads.
    :param run_margins: The margins every member run declared alike on a core rate measure (:func:`_run_margins`),
        read as that measure's margin, since its descriptor declares none.
    :param contended: The cells holding latency read under concurrency, which the bundle withheld — named as the
        reason a comparison or a guardrail on elapsed time could not be read, where it could not.
    :param rigs: Apparatus class id → the class of its rig alone, for each class split on the answering model
        (:func:`~threetears.evals.analysis.cells.rig_of`); a class absent here is its own rig.
    :param standard: What the aspect holds a trial to, which the overall pass rate's per-case shares read
        (:func:`_trial_pass_counts`), as the scoreboard does.
    :param planned_looks: The looks the plan in force allows (:func:`aspect_looks`' ``planned``): each verdict is then
        read at α/L (:func:`~threetears.evals.analysis.significance.looks_alpha`) and a guardrail's ``held`` on the
        interval at :func:`~threetears.evals.analysis.significance.looks_confidence`. None reads every look at α.
    :param taken_looks: The looks taken, this one included; None where they were never recorded. With the plan it says what
        this read may spend on calling a difference (:class:`Undecided`).
    :param reread_order: On a quick-path comparison, each case's place in the complete prefix of its committed
        order (:func:`~threetears.evals.analysis.bundle.trials.bet_places`): every paired comparison on
        a declared range is then read by the mixture bet over its cases in that order, so it keeps its error however
        often cases are added and it is read again (:func:`_corrected_family`). None reads every comparison as before.
    :param redrawn: How many of the comparison's cells recorded no answer and ran or run again, and how many of those
        were cut while they ran (:func:`~threetears.evals.analysis.bundle.trials.redrawn_cells`), which every family
        says where any did (:func:`redrawn_sentence`).
    :param first_result_at: The aspect's first stored result's time, which a quick comparison's lean is set before.
    :param deciding: What the aspect is decided on, where it is no quick comparison.
    :param unfinished: The arms a run of which has trials to come: no guardrail is held on one, nor against one. On a quick
        comparison, whose bets hold at every read, only a guardrail that must never get worse waits for them.
    :param unrun: The trials each cell's runs planned and hold no result of, by case
        (:func:`~threetears.evals.analysis.bundle.counted.trials_unrun`), which such a guardrail counts as unread; None
        where they are not known.
    :return: The family the aspect is decided on, with its leads in ``exploratory``; or none, with the
        reason, when no control resolved. Beside it, every guardrail decided for each arm
        against the control, and the floors' per-case values; with no control, each pair of arms' pass rate per case
        instead (:func:`_choice_contrasts`), what a choice reads, and each arm's figures case by case
        (:func:`_arm_cases`), what a reader of a report is told of two of them. Last, what its campaign calls together
        (:class:`Undecided`), None on a quick comparison, which is decided here.
    """
    guardrail_readings = _guardrail_readings(catalog, measures_judged, declared.design if declared else None)
    if realized.control_arm is None:
        return (
            MultipleComparisons(
                withheld=_no_control(
                    realized,
                    paired=len({variant for variant, _ in results_by_cell}) > 1 and deciding.rated,
                ),
                arm_cases=_arm_cases(
                    results_by_cell,
                    records,
                    catalog=catalog,
                    measures_judged=measures_judged,
                    guardrails=guardrail_readings,
                    contended=contended,
                    standard=standard,
                    profile=profile,
                ),
            ),
            _guardrails_of(
                guardrail_readings,
                [],
                withheld=_no_guardrail(realized) if guardrail_readings else None,
            ),
            _choice_contrasts(results_by_cell, standard=standard, rigs=rigs or {}),
            None
            if reread_order is not None
            else Undecided(
                (),
                deciding.sentence,
                "",
                planned_looks,
                taken_looks,
                redrawn,
                each=deciding.foreseen,
                unfinished=unfinished,
                after_results=deciding.after_results,
                open_ended=deciding.asked and deciding.by != "declared",
            ),
        )
    axes_asked = question_axes(declared)
    # An aspect asked nothing holds every reading on a merit axis, and its family names no aspect.
    family_aspect, axes = (aspect, axes_asked) if axes_asked is not None else (None, [])
    control_variant = realized.control_arm.variant_key
    # The control's cells under an earlier identity predicate are the control, not a rival arm: compared with the
    # control they would read the control against itself under another digest, so they are in no pair.
    not_contrasts = {control_variant} | ({realized.earlier_control.variant_key} if realized.earlier_control else set())

    read_cells = partial(
        _cells_read,
        judged_rows=_by_result(records),
        catalog=catalog,
        measures_judged=measures_judged,
        standard=standard,
        profile=profile,
        continued=reread_order is not None,
    )
    read = read_cells(results_by_cell)
    values = {key: cell.values for key, cell in read.items()}
    observed = {key: cell.observed for key, cell in read.items()}
    ran = {key: _cases_ran(members) for key, members in results_by_cell.items()}
    # The cells that answered nothing: no comparison or guardrail reads one against another, since its readings are its
    # raises stored as misses (:func:`_answered_none`).
    silent_cells = {key for key, members in results_by_cell.items() if _answered_none(members, standard)}
    pairs = [
        (control_key, contrast_key)
        for control_key in sorted(values)
        if control_key[0] == control_variant
        for contrast_key in sorted(values)
        if _rig(contrast_key, rigs) == _rig(control_key, rigs) and contrast_key[0] not in not_contrasts
    ]

    # One answer per pair, stated on every reading the pair is compared on: which pair diverged is a fact
    # about the two arms, and a writer reading one comparison should not have to find it on another.
    pair_confounds = {
        pair: model_contrast_confounds(
            results_by_cell[pair[0]], results_by_cell[pair[1]], observations, profile=profile
        )
        + served_model_confounds((result.id for key in pair for result in results_by_cell[key]), served)
        for pair in pairs
    }

    def range_of(reading: tuple[ComparisonReading, str]) -> tuple[float, float] | None:
        """The range a family reading's per-case values lie on."""
        return reading_range(reading, catalog, measures_judged)

    def whole_pass(
        pair: tuple[CellKey, CellKey], readings: Mapping[tuple[ComparisonReading, str], bool]
    ) -> tuple[ComparisonReading, str] | None:
        """The reading that is the pair's pass rate, case for case (:func:`_repeats_a_reading`), or None: the one check a
        pass is made of, and on a quick comparison any reading it calls that every trial passed exactly where it did
        (:func:`_same_trials`). That is read off the outcomes, which no campaign's may be: there it would count one
        comparison fewer, or let the drop accepted on the pass rate stand for the reading's, by how the trials fell. A quick
        comparison is held to the arms it compares, whatever it reads them on."""
        control_key, contrast_key = pair
        check = _one_check([*results_by_cell[control_key], *results_by_cell[contrast_key]], standard)
        passed: tuple[ComparisonReading, str] = ("trial", TRIAL_PASS_NAME)
        sides = values[control_key].get(passed, {}), values[contrast_key].get(passed, {})
        if not all(sides):
            return None
        repeats = partial(
            _repeats_a_reading,
            readings=readings,
            pair=(values[control_key], values[contrast_key]),
            sides=sides,
            range_of=range_of,
        )
        if repeats(check) or reread_order is None:
            return check if repeats(check) else None
        primary = _question_primary(declared, catalog)
        called = (one for one in sorted(readings) if one != passed and primary in (None, one[1]))
        cells = read[control_key], read[contrast_key]
        return next((one for one in called if repeats(one) and _same_trials(one, cells)), None)

    @cache
    def so_far() -> tuple[dict[CellKey, list[ResultView]], dict[CellKey, _CellReads]]:
        """Each cell's results over the cases the bet has read, and what they read."""
        cells = {
            key: [result for result in members if result.test_case_id in (reread_order or ())]
            for key, members in results_by_cell.items()
        }
        return cells, read_cells(cells)

    def tested_on(readings: dict[tuple[ComparisonReading, str], bool]) -> list[_Tested]:
        """Every contrast against the control on ``readings``, each tested and uncorrected."""
        tested: list[_Tested] = []
        # Where the pass rate is one of the readings, case for case, the two are one hypothesis, read once. A quick
        # comparison asked nothing holds no row for the rate, and still says which of its rows is that rate.
        whole = {pair: whole_pass(pair, readings) for pair in pairs}
        for reading in sorted(readings):
            for control_key, contrast_key in sorted(pairs, key=lambda pair: (pair[0][1], pair[1][0])):
                control_values = values[control_key].get(reading, {})
                contrast_values = values[contrast_key].get(reading, {})
                if not control_values and not contrast_values:
                    continue
                if reading[0] == "trial" and not (control_values and contrast_values):
                    # A side with no usable graded trial has no pass rate; the scoreboard says why, not a contrast.
                    continue
                check = whole.get((control_key, contrast_key))
                if reading[0] == "trial" and check is not None:
                    continue
                threshold, margin_source = _margin_of(reading, catalog, run_margins or {})
                cells, held, whole_sides = results_by_cell, read, None
                if _waits_for_the_bet(control_values, contrast_values, range_of(reading), reread_order):
                    # Every figure of the row is read over the cases its bet has read, or the change could lie outside its
                    # own interval; how many wait is counted beside them.
                    whole_sides = control_values, contrast_values
                    cells, held = so_far()
                    control_values, contrast_values = (
                        held[key].values.get(reading, {}) for key in (control_key, contrast_key)
                    )
                compare = partial(
                    _compare,
                    reading,
                    readings[reading],
                    threshold=threshold,
                    margin_source=margin_source,
                    value_range=range_of(reading),
                    no_turn=tuple(
                        side
                        for side, key in (("control", control_key), ("arm", contrast_key))
                        if reading[0] == "measure"
                        and summary_population(catalog[reading[1]], "scored") == "delivered"
                        and took_no_turn(results_by_cell[key])
                    ),
                    contended=_contended_sides(reading, (control_key, contrast_key), catalog, contended),
                    places=reread_order,
                    silent=tuple(
                        side for side, key in (("control", control_key), ("arm", contrast_key)) if key in silent_cells
                    ),
                )
                one = compare(
                    (control_key, control_values),
                    (contrast_key, contrast_values),
                    observed=(
                        held[control_key].observed.get(reading, {}),
                        held[contrast_key].observed.get(reading, {}),
                    ),
                    ran=(ran[control_key], ran[contrast_key]),
                    whole=whole_sides,
                )
                counts = _counts_on(
                    reading,
                    (cells[control_key], cells[contrast_key]),
                    (held[control_key], held[contrast_key]),
                    readings,
                    range_of,
                    standard,
                )
                one = _read_both_ways(one, counts, (control_key, contrast_key), compare)
                one = _less_what_failed(one, (held[control_key], held[contrast_key]))
                one = _read_as_its_kind(
                    one,
                    (held[control_key], held[contrast_key]),
                    whole_pass=reading == check,
                    catalog=catalog,
                    measures_judged=measures_judged,
                )
                stated = {"mechanism_confounds": pair_confounds[(control_key, contrast_key)]}
                tested.append(one._replace(comparison=one.comparison.model_copy(update=stated)))
        return tested

    readings = _family_readings(axes, catalog, measures_judged)
    exploratory: ComparisonFamily | None = None
    undecided: Undecided | None = None
    if reread_order is not None:
        # A quick comparison is decided on its first grader, or, asked nothing, on every reading together: its pass
        # rate is one of them only where a question is asked.
        if family_aspect is not None:
            readings[("trial", TRIAL_PASS_NAME)] = True
        tested = [_by_direction(one) for one in tested_on(readings)]
        family = _corrected_family(
            family_aspect,
            axes,
            tested,
            looks=planned_looks,
            rereadable=True,
            redrawn=redrawn,
            primary=_question_primary(declared, catalog),
            lean=_question_lean(declared, first_result_at),
        )
        rule = _question_advice(declared, catalog)
        family = _held(_inside_its_margin(_advised(family, tested, rule), tested, rule), tested, rule)
        family = _with_luck(family, tested)
    else:
        tested = tested_on({**readings, ("trial", TRIAL_PASS_NAME): True})
        decided: list[_Tested] = []
        leads: list[_Tested] = []
        carried: set[str] = set()
        for one in tested:
            held = (one.comparison.reading, one.comparison.name)
            decides = deciding.holds(held, catalog, whole_pass=one.comparison.whole_pass)
            (decided if decides else leads).append(one)
            carried |= deciding.primary(held, whole_pass=one.comparison.whole_pass)
        # Its margins are read here, by the bounded test over the aspect's own rows; what it calls better or worse is the
        # campaign's to say, over every aspect's (:func:`called_together`).
        family = _corrected_family(
            family_aspect, axes, decided, looks=_margin_parts(planned_looks, taken_looks), redrawn=redrawn
        )
        family = family.model_copy(update={"primary_readings": list(deciding.primaries), "decided_by": deciding.by})
        undecided = Undecided(
            tuple(decided),
            deciding.sentence,
            deciding.missing(carried),
            planned_looks,
            taken_looks,
            redrawn,
            each=len({_decided_on(one.comparison) for one in decided}) + len(deciding.uncarried(carried))
            if decided
            else 0
            if tested and deciding.by == "nothing"
            else deciding.foreseen,
            unfinished=unfinished,
            after_results=deciding.after_results,
            open_ended=deciding.asked and deciding.by != "declared",
            foreseen=deciding.foreseen,
        )
        exploratory = _lead_family(family_aspect, axes, leads, looks=planned_looks, redrawn=redrawn)

    @cache
    def answered_cases() -> frozenset[str]:
        """The cases some arm answered, so what applies to them is known."""
        return frozenset(
            one.test_case_id
            for members in results_by_cell.values()
            for one in members
            if classify_result(one) is ResultOutcome.OK
        )

    def guarded(reading: tuple[ReadingKind, str], control_key: CellKey, contrast_key: CellKey) -> GuardrailCheck:
        """One guardrail for one arm: a count of cases where its margin is declared as 0, its interval otherwise."""
        guardrail, sides = guardrail_readings[reading], (read[control_key], read[contrast_key])
        waits_on = (control_key[0] in unfinished, contrast_key[0] in unfinished)
        contended_sides = _contended_sides(reading, (control_key, contrast_key), catalog, contended)
        if guardrail.margin == 0:
            missing = [
                _missing_on(
                    reading,
                    _last_answers(results_by_cell[key]) if reread_order is not None else results_by_cell[key],
                    (unrun or {}).get(key, {}),
                    applying=standard.case_readings,
                    answered=answered_cases(),
                )
                for key in (control_key, contrast_key)
            ]
            return _never_check(
                reading,
                guardrail,
                (control_key, sides[0]),
                (contrast_key, sides[1]),
                missing=(missing[0], missing[1]),
                contended=contended_sides,
                waits_on=waits_on,
            )
        return _guardrail_check(
            reading,
            guardrail,
            (control_key, values[control_key].get(reading, {})),
            (contrast_key, values[contrast_key].get(reading, {})),
            counts=(sides[0].counts.get(reading), sides[1].counts.get(reading)),
            left_out=_left_out_on(reading, sides),
            failed=(sides[0].failed_left_out.get(reading, 0), sides[1].failed_left_out.get(reading, 0)),
            contended=contended_sides,
            looks=planned_looks,
            waits_on=waits_on if reread_order is None else (False, False),
        )

    def guarded_pairs(reading: tuple[ReadingKind, str]) -> list[tuple[CellKey, CellKey]]:
        """The pairs of set-ups one guardrail is read on. One that must never get worse is not read on a pair with no case in
        common where each of the two shares some with another set-up of the other version, as when cases are added under a
        model the provider has moved: no further case could settle that pair, and every case and lost trial of either is
        counted on the pair it shares cases in."""
        held = {
            (control_key, contrast_key): values[control_key].get(reading, {}).keys()
            & values[contrast_key].get(reading, {}).keys()
            for control_key, contrast_key in sorted(pairs, key=lambda pair: (pair[0][1], pair[1][0]))
            if (values[control_key].get(reading) or values[contrast_key].get(reading))
            and not {control_key, contrast_key} & silent_cells
        }
        if guardrail_readings[reading].margin != 0:
            return list(held)
        # Each set-up, with the version it shares a case with.
        sharing = {
            one for (ours, theirs), shared in held.items() if shared for one in ((ours, theirs[0]), (theirs, ours[0]))
        }
        return [
            (ours, theirs)
            for (ours, theirs), shared in held.items()
            if shared or not {(ours, theirs[0]), (theirs, ours[0])} <= sharing
        ]

    checks = [guarded(reading, *pair) for reading in sorted(guardrail_readings) for pair in guarded_pairs(reading)]
    floor_contrasts = [
        _floor_contrast(
            reading,
            (control_key, values[control_key].get(reading, {})),
            (contrast_key, values[contrast_key].get(reading, {})),
            trials=(read[control_key].passes, read[contrast_key].passes) if reading[0] == "trial" else None,
            observed=(observed[control_key].get(reading, {}), observed[contrast_key].get(reading, {})),
        )
        for reading in (("trial", TRIAL_PASS_NAME), ("measure", FLOOR_COST_MEASURE))
        for control_key, contrast_key in sorted(pairs, key=lambda pair: (pair[0][1], pair[1][0]))
        if values[control_key].get(reading) and values[contrast_key].get(reading)
    ]
    descriptive = [
        _descriptive_contrast(
            name,
            (control_key, values[control_key].get(("measure", name), {})),
            (contrast_key, values[contrast_key].get(("measure", name), {})),
            observed=(
                observed[control_key].get(("measure", name), {}),
                observed[contrast_key].get(("measure", name), {}),
            ),
        )
        for name in described_measures(catalog)
        for control_key, contrast_key in sorted(pairs, key=lambda pair: (pair[0][1], pair[1][0]))
        if values[control_key].get(("measure", name))
        and values[contrast_key].get(("measure", name))
        and not {control_key, contrast_key} & silent_cells
        and not _contended_sides(("measure", name), (control_key, contrast_key), catalog, contended)
    ]
    return (
        MultipleComparisons(families=[family], exploratory=exploratory, descriptive=descriptive),
        _guardrails_of(guardrail_readings, checks),
        [contrast for contrast in floor_contrasts if contrast is not None],
        undecided,
    )


class IdenticalArmsReadings(NamedTuple):
    """One arm's second set-up read against its first on every reading, each tested and not yet corrected: what
    :func:`identical_arms_family` corrects with the same pair's readings on every other aspect.

    :ivar tested: The readings' tests, in reading order, each uncorrected.
    :ivar decides: Whether the aspect is decided on each, in the same order.
    :ivar waits: Whether a run of the arm has trials to come, so nothing is called yet.
    :ivar planned: The looks the plan in force allows; None where none is.
    :ivar taken: The looks its aspect's calls are read at; None where they were never recorded, which reads as the first.
    """

    tested: tuple[_Tested, ...]
    decides: tuple[bool, ...]
    waits: bool = False
    planned: int | None = None
    taken: int | None = None

    @property
    def samples(self) -> list[tuple[list[float], list[float]]]:
        """Each reading's per-case values, the first set-up's and the second's, in reading order."""
        return [one.samples for one in self.tested]

    @property
    def undecided(self) -> Undecided:
        """The readings its aspect is decided on, as the rule that calls arms takes an aspect's."""
        tested = tuple(one for one, decides in zip(self.tested, self.decides, strict=True) if decides)
        return Undecided(
            tested,
            "",
            "",
            self.planned,
            self.taken,
            RedrawnCells(),
            each=len(tested),
            unfinished=frozenset(one.comparison.control.variant_key for one in tested) if self.waits else frozenset(),
        )


def identical_arms_readings(
    declared: AspectDeclaration | None,
    first: tuple[CellKey, Sequence[ResultView]],
    again: tuple[CellKey, Sequence[ResultView]],
    records: Sequence[ScoreRecord],
    *,
    catalog: dict[str, MetricDescriptor],
    measures_judged: list[JudgedMeasure],
    profile: HostProfile,
    run_margins: Mapping[str, float] | None = None,
    standard: PassStandard,
    deciding: DecidedOn,
    waits: bool = False,
) -> IdenticalArmsReadings:
    """Test an arm's second set-up against its first, as the A/A check reads it: on every reading the aspect's contrasts
    read, through the functions they are read by, each test uncorrected until :func:`identical_arms_family` corrects
    every pair of the campaign together.

    The readings are the question's family's (:func:`multiple_comparisons`): the merit axes it asks about and, where a
    question is asked, the overall pass rate, except where the pair's pass rate is its one check case for case; with no
    question, every reading on a merit axis. Each is tested paired by case where the two share two cases, as every
    contrast is (:func:`_compare`), with the equivalence test at the reading's declared margin where it declares one.

    :param declared: What the campaign declared, as the aspect reads it.
    :param first: The arm's first set-up, its cell and results.
    :param again: The arm set up again, its cell and results.
    :param records: The score projection rows of both sides' results, where judged scores live.
    :param catalog: The bundle's measure catalog.
    :param measures_judged: The bundle's judged measures.
    :param profile: The host whose vocabulary this reads.
    :param run_margins: The margins every member run declared alike on a core rate measure.
    :param standard: What the aspect holds a trial to.
    :param deciding: What the aspect is decided on: the readings whose calls the check speaks for.
    :param waits: Whether a run of the arm has trials to come.
    :return: The pair's tests, the first set-up as control and the second as contrast.
    """
    readings = _family_readings(question_axes(declared) or [], catalog, measures_judged)
    readings[("trial", TRIAL_PASS_NAME)] = True
    # Keyed by position: the two set-ups are one arm's, and may stand under one rig.
    before, after = _cells_read(
        {("first", first[0][1]): list(first[1]), ("again", again[0][1]): list(again[1])},
        _by_result(records),
        catalog=catalog,
        measures_judged=measures_judged,
        standard=standard,
        profile=profile,
    ).values()

    def range_of(reading: tuple[ComparisonReading, str]) -> tuple[float, float] | None:
        return reading_range(reading, catalog, measures_judged)

    passed: tuple[ComparisonReading, str] = ("trial", TRIAL_PASS_NAME)
    shares = before.values.get(passed, {}), after.values.get(passed, {})
    check = _one_check([*first[1], *again[1]], standard)
    whole = all(shares) and _repeats_a_reading(check, readings, (before.values, after.values), shares, range_of)
    tested: list[_Tested] = []
    decides: list[bool] = []
    for reading in sorted(readings):
        first_values, again_values = before.values.get(reading, {}), after.values.get(reading, {})
        if not first_values and not again_values:
            continue
        if reading[0] == "trial" and not (first_values and again_values):
            continue
        if reading[0] == "trial" and whole:
            continue
        threshold, margin_source = _margin_of(reading, catalog, run_margins or {})
        compare = partial(
            _compare,
            reading,
            readings[reading],
            threshold=threshold,
            margin_source=margin_source,
            value_range=range_of(reading),
        )
        one = compare(
            (first[0], first_values),
            (again[0], again_values),
            observed=(before.observed.get(reading, {}), after.observed.get(reading, {})),
        )
        counts = _counts_on(reading, (first[1], again[1]), (before, after), readings, range_of, standard)
        one = _read_both_ways(one, counts, (first[0], again[0]), compare)
        one = _read_as_its_kind(
            _less_what_failed(one, (before, after)),
            (before, after),
            whole_pass=whole and reading == check,
            catalog=catalog,
            measures_judged=measures_judged,
        )
        tested.append(one)
        decides.append(deciding.holds(reading, catalog, whole_pass=one.comparison.whole_pass))
    return IdenticalArmsReadings(tuple(tested), tuple(decides), waits)


def identical_arms_family(pairs: Sequence[IdenticalArmsReadings]) -> list[list[FamilyComparison]]:
    """Read one arm's second set-up against its first over every aspect: the one owner of the A/A check's correction.

    **A gap between the two is called by the rule that calls arms** (:func:`_read_together`): the readings each aspect is
    decided on, every aspect's together, each read by its own test at the part of the 5% this read of its aspect may
    spend. Read more strictly, the check would stay quiet on a gap that is called on an arm, and vouch for a call it could
    never have caught. A reading that decides nothing is called nothing, as it is of an arm, and keeps its own figures.

    **That the two are level** is a claim about how big the gap could be, read by its own test and corrected by Holm's
    method over every reading of the pair (:func:`_corrected_family`).

    :param pairs: The pair's tests on each aspect, from :func:`identical_arms_readings`, in the campaign's order.
    :return: Each aspect's comparisons, corrected, in the order given; the first set-up as control and the second as
        contrast.
    """
    margins = iter(_corrected_family(None, [], [one for pair in pairs for one in pair.tested]).comparisons)
    aspects = [pair.undecided for pair in pairs]
    rows, read = _read_together(aspects)
    corrected = []
    for place, (pair, aspect) in enumerate(zip(pairs, aspects, strict=True)):
        places = iter(range(len(aspect.tested)))
        step = step_edge(aspect.share, rows) if aspect.share and rows else None
        comparisons = []
        for one, decides in zip(pair.tested, pair.decides, strict=True):
            held = next(margins)
            if decides:
                called = read.get((place, next(places)))
                if called is not None:
                    held = _called(held, *called, aspect, step=step, margin_alpha=SIGNIFICANCE_ALPHA)
            elif one.p_raw is not None:
                within = held.equivalence_p_adjusted
                held = _lead(one, SIGNIFICANCE_ALPHA)
                if within is not None and within < SIGNIFICANCE_ALPHA:
                    shown = {"verdict": "equivalent", "equivalence_p_adjusted": within, "not_separated_reason": None}
                    held = held.model_copy(update=shown)
            comparisons.append(held)
        corrected.append(comparisons)
    return corrected


def _rig(key: CellKey, rigs: Mapping[str, str] | None) -> str:
    """The rig a cell was measured under: its class's rig where the class is split on the answering model."""
    return (rigs or {}).get(key[1], key[1])


def _by_result(records: Iterable[ScoreRecord]) -> dict[str, list[ScoreRecord]]:
    """The projected judged scores of each result, by its id."""
    rows: dict[str, list[ScoreRecord]] = {}
    for record in records:
        rows.setdefault(record.result_id, []).append(record)
    return rows


def _arm_cases(
    results_by_cell: Mapping[CellKey, list[ResultView]],
    records: Iterable[ScoreRecord],
    *,
    catalog: dict[str, MetricDescriptor],
    measures_judged: list[JudgedMeasure],
    guardrails: Collection[tuple[ComparisonReading, str]],
    contended: Collection[CellKey],
    standard: PassStandard,
    profile: HostProfile,
) -> list[ArmCases]:
    """With no control, each cell's figures case by case on the readings a comparison with one would read: the pass rate,
    every reading a family or a guardrail holds, and the measures with no better end (:func:`described_measures`).

    What the families leave out is left out here: a cell that answered nothing, and a time read under concurrency.

    :return: One entry per cell holding any, in cell order.
    """
    readings = sorted(
        {
            ("trial", TRIAL_PASS_NAME),
            *_family_readings([], catalog, measures_judged),
            *guardrails,
            *(("measure", name) for name in described_measures(catalog)),
        }
    )
    read = _cells_read(
        results_by_cell,
        _by_result(records),
        catalog=catalog,
        measures_judged=measures_judged,
        standard=standard,
        profile=profile,
    )
    held: list[ArmCases] = []
    for key, members in sorted(results_by_cell.items()):
        if _answered_none(members, standard):
            continue
        by_reading, counted, passes = read[key].values, read[key].observed, read[key].passes
        shares = passes.shares()
        found: dict[tuple[ComparisonReading, str], dict[str, tuple[float, int]]] = {
            ("trial", TRIAL_PASS_NAME): {case: (share, passes.graded[case][1]) for case, share in shares.items()}
        }
        for reading in readings:
            if reading in by_reading and not _contended_sides(reading, (key, key), catalog, contended):
                found[reading] = {case: (value, counted[reading][case]) for case, value in by_reading[reading].items()}
        # Each reading's unread trials, the pass's own on the pass and on the one check it is made of, read case for case
        # as the pass is.
        check = _one_check(members, standard) if passes.unknown else None
        alike = check is not None and {case: value for case, (value, _) in found.get(check, {}).items()} == shares
        unread: dict[tuple[ComparisonReading, str], dict[str, int]] = {
            reading: counts.unknown
            for reading, counts in read[key].counts.items()
            if counts.unknown and (reading in found or reading[0] == "trial")
        }
        unread |= {reading: by_case for reading, by_case in read[key].left_out.items() if reading in found}
        if check is not None and alike:
            unread[check] = passes.unknown
        cases = sorted(
            {case for shown in found.values() for case in shown} | {case for n in unread.values() for case in n}
        )
        values: dict[ComparisonReading, dict[str, list[tuple[float, int] | None]]] = {}
        for (kind, name), by_case in sorted(found.items()):
            if by_case:
                values.setdefault(kind, {})[name] = [by_case.get(case) for case in cases]
        unknown: dict[ComparisonReading, dict[str, list[int]]] = {}
        for (kind, name), by_unread in sorted(unread.items()):
            unknown.setdefault(kind, {})[name] = [by_unread.get(case, 0) for case in cases]
        failed: dict[Literal["measure", "judged"], dict[str, int]] = {}
        for (kind, name), count in sorted(read[key].failed_left_out.items()):
            if kind != "trial" and (kind, name) in found:
                failed.setdefault(kind, {})[name] = count
        if values:
            held.append(
                ArmCases(
                    variant_key=key[0],
                    apparatus_class_id=key[1],
                    cases=cases,
                    values=values,
                    unknown_passes=unknown,
                    failed_left_out=failed,
                    ran=passes.ran,
                )
            )
    if any(cell.unknown_passes for cell in held):
        return held
    # What each ran is said beside its unread trials, and nowhere where there are none.
    return [cell.model_copy(update={"ran": None}) for cell in held]


def _choice_contrasts(
    results_by_cell: dict[CellKey, list[ResultView]],
    *,
    standard: PassStandard,
    rigs: Mapping[str, str],
) -> list[FloorContrast]:
    """With no control, every pair of arms under one rig on the overall pass rate, per case: what a choice's pairwise
    readings read. The pair's ``control`` is the arm first in variant-key order, a position and never a role. Two
    cells of ONE arm, split on the model that answered it, are no pair: a choice is between arms.

    :return: One contrast per pair of cells under one rig with two cases a side, in variant-key order.
    """
    trials = {key: _trial_pass_counts(members, standard) for key, members in results_by_cell.items()}
    values = {key: counts.shares() for key, counts in trials.items()}
    keys = sorted(values)
    contrasts = [
        _floor_contrast(
            ("trial", TRIAL_PASS_NAME),
            (first, values[first]),
            (second, values[second]),
            trials=(trials[first], trials[second]),
        )
        for index, first in enumerate(keys)
        for second in keys[index + 1 :]
        if first[0] != second[0] and _rig(first, rigs) == _rig(second, rigs) and values[first] and values[second]
    ]
    return [contrast for contrast in contrasts if contrast is not None]


def _floor_contrast(
    reading: tuple[ComparisonReading, str],
    control: tuple[CellKey, dict[str, float]],
    contrast: tuple[CellKey, dict[str, float]],
    *,
    trials: tuple[ReadingCounts, ReadingCounts] | None = None,
    observed: tuple[Mapping[str, int], Mapping[str, int]] | None = None,
) -> FloorContrast | None:
    """One arm against the control under one rig on a reading a floor reads, its samples as a comparison's would be
    (:func:`_test_samples`), and, where ``trials`` gives each side's passed and usable trials per case, both case for
    case beside them, with how many observations each value is the mean of where ``observed`` says; None where a side has
    fewer than two cases, which no interval reads."""
    control_values, contrast_values = control[1], contrast[1]
    a, b, paired = _test_samples(control_values, contrast_values)
    if len(a) < 2 or len(b) < 2:
        return None
    kind, name = reading
    case_trials = case_passed = None
    if trials is not None:
        cases_a, cases_b, _ = contrast_cases(control_values, contrast_values)
        ours, theirs = trials[0].graded, trials[1].graded
        case_trials = ([ours[case][1] for case in cases_a], [theirs[case][1] for case in cases_b])
        case_passed = ([int(ours[case][0]) for case in cases_a], [int(theirs[case][0]) for case in cases_b])
    return FloorContrast(
        reading="trial" if kind == "trial" else "measure",
        name=name,
        control=_compared_cell(control, a),
        contrast=_compared_cell(contrast, b),
        test="paired" if paired else "unpaired",
        case_values=(list(a), list(b)),
        case_trials=case_trials,
        case_passed=case_passed,
        unknown_passes=None if trials is None else unknown_passes_of(*trials),
        case_observations=_observations(control_values, contrast_values, observed),
    )


def reading_scope(
    declared: AspectDeclaration | None,
    catalog: dict[str, MetricDescriptor],
    measures_judged: list[JudgedMeasure],
    *,
    first_result_at: str | None,
    looks: Looks | None = None,
    deciding: DecidedOn | None,
    results: Iterable[ResultView],
    standard: PassStandard,
) -> ReadingScope:
    """Label the readings an asked aspect is not decided on exploratory — or, with nothing asked, say so once —
    name each criterion set after the aspect's readings were visible, and say how often its test was looked at.

    The rule the family is built by (``deciding``, :func:`~threetears.evals.analysis.bundle.deciding.what_decides`,
    over the axes the question names), so a reading is exploratory exactly when the decision family could not test it;
    on a quick comparison (``deciding`` None), when its question does not ask about it. The one check a pass is made of
    is the pass rate. A criterion set after the aspect's first result labels nothing: it is disclosed with its time
    (:func:`~threetears.evals.analysis.bundle.schema.late_criteria`), but for a quick comparison that asks nothing: the
    code that ran it chose what it compares, whenever it was filed. ``looks`` is :func:`aspect_looks`'; ``results``
    are the aspect's, and ``standard`` what it holds each to.
    """
    late = late_criteria(declared, first_result_at)
    axes = question_axes(declared)
    if axes is None:
        if deciding is None:
            late = [one for one in late if one.criterion not in ("aspect", "control")]
        return ReadingScope(
            questions_declared=False, late_criteria=late, disclosure=unasked_disclosure(declared, deciding), looks=looks
        )
    check = _one_check(results, standard)

    def decides(reading: tuple[ComparisonReading, str]) -> bool:
        return deciding is None or deciding.holds(reading, catalog, whole_pass=reading == check)

    return ReadingScope(
        questions_declared=True,
        late_criteria=late,
        looks=looks,
        exploratory_measures=sorted(
            name
            for name, descriptor in catalog.items()
            if not descriptor.guardrail
            and (not axis_in_question_scope(descriptor.merit_axis, axes) or not decides(("measure", name)))
        ),
        exploratory_dimensions=sorted(
            measure.name
            for measure in measures_judged
            if measure.axis == "capability"
            and (not axis_in_question_scope(JUDGED_MERIT_AXIS, axes) or not decides(("judged", measure.name)))
        ),
    )


def aspect_looks(
    runs: Iterable[EvalRun],
    results_by_cell: Mapping[CellKey, Iterable[ResultView]],
    *,
    control: str | None,
    planned: int | None,
    declared_at: str | None,
    membership: Sequence[MembershipChange],
    plannable: bool,
    unread: Sequence[VersionRun] = (),
    unresolved: bool = False,
) -> AspectLooks:
    """How often each of the aspect's contrasts was looked at
    (:func:`~threetears.evals.analysis.significance.looks_taken`), and what decides whether a plan was in force; the
    aspect's own looks are the most any one of them has had (:meth:`AspectLooks.over`).

    A contrast is the control's arm against another arm, or, with no control, any two arms. Every fact is read from
    what is stored, so removing a run never erases a look it made:

    - **Each result** reaches the contrast when it was scored, or, for a run that first joined the aspect after it was
      scored, when the run joined (:attr:`~threetears.evals.kernel.declaration.Aspect.membership`). Its occasion is
      the decision to collect it: its launch, together with every launch made before anything of the first could be
      read (:func:`_decisions`). A run that joined late is still its launch's where it was running when the comparison
      could first be read, as if it had joined when it was launched; one that had finished by then and was left out
      was put in with its results there to see, so its joining is the occasion. A launch that was stopped and taken up
      again is one launch: while it stands stopped no comparison it feeds is called (:func:`called_together`).
    - **Each run that left** is counted by what its departure recorded: when its evidence first reached the aspect
      (its first result, or its later joining), under its launch, for the contrasts that read its arm, and for every
      contrast where its arm is not known. A run that held no result brought no evidence. An
      archived one is among them, at no known time: when it was archived is not stored, so what it held is taken to
      have been compared.
    - **Each write that removed runs, or put back runs removed before,** is an occasion where it left runs together
      that were not read together before (:func:`_recompositions`): runs taken out and put back are the same evidence.
    - **Each re-measure** that read a value again is one occasion, at when it finished (or began, where it has not),
      whichever of the runs it covered: a re-measure is stored on each run, and those that moved runs to the same
      definitions are one pass. One that found nothing to read again changed no reading and is none. **Each
      re-judge** is read per result (``rejudged_at``), of every kind a result carries
      (:func:`~threetears.evals.kernel.result_reading.rejudge_records`): of its judged dims, of its claim criteria,
      and their re-grades under a later definition, each of which changes what the result reads.

    **Looks were not recorded** (``recorded`` false) where a member's joining was never recorded: it
    joined before durable 17.3 recorded membership. Its runs' stored occasions are how they were stored, not occasions
    anyone could read a verdict on, and old runs joined in one write are dated each by its own launch, so the count can
    be too high as well as too low: it is given as ``evidence_changes``, never as looks, and never as a bound. A silent
    past is stated as not recorded, never assumed to hold no looks and never assumed to hold the most. What is
    recorded is still stated: the first comparison, and each occasion after it that is not a launch of a run whose
    joining was never recorded, is a look whatever the past held, so ``taken`` is that count, a lower count
    (``lower_bound``), where it is more than one; None where it is one.

    **Sizes** (``launched``, ``largest_step``): the fewest cases any contrast read at its first look and the most one
    later occasion added (:func:`~threetears.evals.analysis.significance.look_sizes`), which a reference rate's setting
    is checked against.

    **The count is a lower bound** (``lower_bound``) where a fact it needs is not stored: a run that left with no first
    result recorded (a deleted run), an archived member of a contrast's arms (``unread``) or an ``unresolved`` one, any time a
    look is dated by that cannot be ordered (a result's, a joining's or a leaving's, a re-measure's, a re-judge's), or
    any re-judge after the first look.

    **A plan declared after the first look is no plan** (``planned`` None, ``late_plan`` the looks it named): the
    looks it would count were taken before it, perhaps read at α. The first look here is timed by when both arms first
    held a scored result, whichever campaign the runs were in then, and the plan by the aspect's ``declared_at``; a
    plan with no recorded time cannot be shown to precede it, and is read as late.

    :param runs: The aspect's resolved member runs.
    :param results_by_cell: Each cell's results.
    :param control: The control arm's variant key; None where no control resolved.
    :param planned: The looks the aspect's design plans (``AspectDesign.planned_looks``); None where none is.
    :param declared_at: When the aspect's design, and so its plan, was declared; None where no time is recorded.
    :param membership: The aspect's membership record.
    :param plannable: Whether the campaign was created once looks were counted (``EvalCampaign.looks_rule``).
    :param unread: The runs the aspect held whose results are not read here and whose arm is known: archived, or taken
        out since.
    :param unresolved: Whether a member run did not resolve, so nothing of it is known.
    :return: The looks, by contrast.
    """
    by_id = {run.id: run for run in runs}
    joined = {change.run_id for change in membership if change.change == "joined"}
    recorded = all(run_id in joined for run_id in by_id)
    arm_of = {run.id: run.version for run in unread}
    archived = [run for run in unread if run.archived and run.held]
    membership = [*membership, *(change for run in archived if (change := _archived(run)) is not None)]
    unknown_leaving = {run.id for run in archived}
    spells = {run_id: _spells(run_id, membership) for run_id in by_id}
    launches = _launches(by_id)
    lower = unresolved or any(ordered(change.at) is None for change in membership)
    held_by_arm: dict[str, list[_HeldResult]] = {}
    scored_first: dict[str, datetime] = {}
    rejudges: dict[str, list[list[datetime]]] = {}
    arm_runs: dict[str, set[str]] = {}
    for (variant, _), members in results_by_cell.items():
        for result in members:
            run = by_id.get(result.eval_run_id)
            if run is None:
                continue
            at = ordered(result.scored_at)
            # Dated by its run where its own time cannot be ordered, so a look it made may be missed.
            lower = lower or at is None
            scored = at or ordered(run.created_at)
            if scored is None:
                continue
            scored_first[variant] = min(scored, scored_first.get(variant, scored))
            held_by_arm.setdefault(variant, []).append(
                _HeldResult(
                    run_id=run.id,
                    arm=variant,
                    case=result.test_case_id,
                    scored=scored,
                    reached=next((max(scored, start) for start, end in spells[run.id] if scored < end), scored),
                    launch=launches[run.id].key,
                )
            )
            arm_runs.setdefault(variant, set()).add(run.id)
            rejudged = [ordered(rescore.rejudged_at) for rescore in rejudge_records(result)]
            lower = lower or None in rejudged
            rejudges.setdefault(variant, []).append([at for at in rejudged if at is not None])
    # A run that left and is held again is read from its own results, and one that held none brought no evidence.
    brought = {change.run_id for change in membership if change.change == "left" and not change.empty}
    gone = [change for change in membership if change.run_id not in by_id and change.run_id in brought]
    departed: list[_Departed] = []
    undated: list[str | None] = []
    for index, change in enumerate(gone):
        if change.change != "left" or change.empty:
            continue
        arm = arm_of.get(change.run_id)
        if (reached := _first_result(change)) is None:
            undated.append(arm)
            continue
        left = None if change.run_id in unknown_leaving else ordered(change.at)
        rejoined = [
            at
            for earlier in gone[:index]
            if earlier.change == "joined"
            and earlier.run_id == change.run_id
            and (at := ordered(earlier.at)) is not None
        ]
        if rejoined and rejoined[-1] > reached:
            departed.append(_Departed(rejoined[-1], ("membership", rejoined[-1]), arm, reached, left))
        else:
            occasion = ("launch", change.launch or change.run_id)
            departed.append(_Departed(reached, occasion, arm, reached, left))
    arms = sorted(held_by_arm)
    pairs = (
        [(control, arm) for arm in arms if arm != control]
        if control in held_by_arm
        else [(first, second) for index, first in enumerate(arms) for second in arms[index + 1 :]]
    )
    remeasured: dict[str, list[tuple[datetime, Hashable]]] = {}
    for run in by_id.values():
        for remeasure in run.measure_remeasures:
            if not (remeasure.reread or remeasure.recut):
                continue
            if (at := ordered(remeasure.completed_at or remeasure.remeasured_at)) is None:
                lower = True
                continue
            remeasured.setdefault(run.id, []).append((at, ("remeasure", tuple(sorted(remeasure.now.items())))))
    looked: list[_PairLooks] = []
    for pair in pairs:
        # A run of an arm this contrast does not read moved nothing here; one whose arm is not known may have.
        reads: Collection[str | None] = {*pair, None}
        pair_gone = [change for change in gone if arm_of.get(change.run_id) in reads]
        pair_left = _once_compared(pair, held_by_arm, [one for one in departed if one.arm in reads])
        pair_runs = sorted(arm_runs[pair[0]] | arm_runs[pair[1]])
        held = [*held_by_arm[pair[0]], *held_by_arm[pair[1]]]
        decided = _decisions(held, launches, [one.scored for one in pair_left])
        pair_deliveries = _deliveries(held, decided)
        pair_changes = [
            *_recompositions(held, pair, pair_gone, membership, pair_left, arm_of),
            *(change for run_id in pair_runs for change in remeasured.get(run_id, ())),
        ]
        pair_departed = [(one.reached, decided.get(one.occasion, one.occasion)) for one in pair_left]
        pair_rejudges = [*rejudges[pair[0]], *rejudges[pair[1]]]
        counted = looks_taken(
            pair_deliveries, arms=pair, changes=pair_changes, departed=pair_departed, rejudges=pair_rejudges
        )
        if counted is None:
            continue
        since = None
        if not recorded:
            # The launches of runs whose joining was never recorded: occasions of how the runs were stored, not
            # recorded looks.
            stored = {decided[one.launch] for one in held if one.run_id not in joined}
            uncounted = stored - {decided[one.launch] for one in held if one.run_id in joined}
            recent = looks_taken(
                pair_deliveries,
                arms=pair,
                changes=pair_changes,
                departed=pair_departed,
                rejudges=pair_rejudges,
                uncounted=uncounted,
            )
            since = recent[0] if recent is not None else 1
        looked.append(
            _PairLooks(
                arms=pair,
                taken=counted[0],
                lower=counted[1]
                or any(arm in reads for arm in undated)
                or any(run.version in reads for run in archived if run.first is not None or run.undated),
                since=since,
                sizes=look_sizes(pair_deliveries, arms=pair),
                # When its evidence could first be compared, whichever campaign held the runs then: both arms holding a
                # scored result, or a departed run's first result where its arm is not known.
                compared=min(
                    [
                        max(
                            min([scored_first[arm], *(one.scored for one in pair_left if one.arm == arm)])
                            for arm in pair
                        ),
                        *(one.scored for one in pair_left if one.arm is None),
                    ]
                ),
            )
        )
    return AspectLooks(
        looked,
        planned=planned,
        declared=ordered(declared_at),
        plannable=plannable,
        lower=lower,
        recorded=recorded,
    )


class _PairLooks(NamedTuple):
    """How often one contrast was looked at.

    :ivar arms: Its two arms.
    :ivar taken: Its looks.
    :ivar lower: Whether a fact they are counted by is not stored.
    :ivar since: The looks recorded since, where a member's joining never was; None where every one was.
    :ivar sizes: The cases its first look read, and the most a later one added; None where neither can be said.
    :ivar compared: When its evidence could first be compared.
    """

    arms: tuple[str, str]
    taken: int
    lower: bool
    since: int | None
    sizes: tuple[int, int] | None
    compared: datetime


class AspectLooks(NamedTuple):
    """How often each contrast of an aspect was looked at (:func:`aspect_looks`), kept apart until its campaign has said
    which arms came late: a late one's looks spend nothing of the others'.

    :ivar pairs: Each contrast's.
    :ivar planned: The looks its design plans; None where none is.
    :ivar declared: When it was declared; None where that is not recorded.
    :ivar plannable: Whether the campaign was created once looks were counted.
    :ivar lower: Whether a fact every contrast is counted by is not stored.
    :ivar recorded: Whether every member's joining was recorded.
    """

    pairs: Sequence[_PairLooks]
    planned: int | None
    declared: datetime | None
    plannable: bool
    lower: bool
    recorded: bool

    def in_force_since(self) -> datetime | None:
        """When the plan of looks in force was declared; None where none is, or it came after the first look."""
        if self.planned is None or self.declared is None:
            return None
        first = min((pair.compared for pair in self.pairs), default=None)
        return self.declared if first is None or self.declared <= first else None

    def over(self, late: Collection[str] = ()) -> Looks | None:
        """The aspect's looks over every contrast that reads no ``late`` arm.

        :param late: The arms that came late (:mod:`~threetears.evals.analysis.bundle.counted`).
        :return: They; None where no two arms hold a result, so there is no contrast, or where they say nothing past one
            look with no plan (:func:`_one_look_and_nothing_else`), so a bundle that could only have been read once is
            written as it was before looks were counted.
        """
        pairs = [pair for pair in self.pairs if not set(pair.arms) & set(late)]
        if not pairs:
            return None
        taken = max(pair.taken for pair in pairs)
        first_compared = min(pair.compared for pair in pairs)
        in_force = self.planned is not None and self.declared is not None and self.declared <= first_compared
        # Not recorded: the first comparison and the looks recorded since, a lower count, where any were.
        recorded_since = max((pair.since for pair in pairs if pair.since is not None), default=1)
        sizes = [pair.sizes for pair in pairs if pair.sizes is not None]
        looks = Looks(
            planned=self.planned if in_force else None,
            taken=taken if self.recorded else (recorded_since if recorded_since > 1 else None),
            plannable=self.plannable,
            lower_bound=(self.lower or any(pair.lower for pair in pairs)) if self.recorded else recorded_since > 1,
            recorded=self.recorded,
            evidence_changes=None if self.recorded else taken,
            launched=min((launch for launch, _ in sizes), default=None),
            largest_step=max((step for _, step in sizes), default=None),
            late_plan=self.planned if self.planned is not None and not in_force else None,
        )
        return None if _one_look_and_nothing_else(looks) else looks


class _Departed(NamedTuple):
    """A run the aspect no longer reads: when its evidence reached it, by which occasion, its arm (None where that is not
    known), when its first result was scored, and when it left (None where that cannot be ordered)."""

    reached: datetime
    occasion: Hashable
    arm: str | None
    scored: datetime
    left: datetime | None


def _once_compared(
    pair: tuple[str, str], held: Mapping[str, Sequence[_HeldResult]], departed: Sequence[_Departed]
) -> list[_Departed]:
    """The departed runs a contrast read, each dated by when it could first be compared: once both arms held a result. One
    that had left by then was never compared; one of no known arm is taken to have been, as soon as it held a result."""
    starts = [
        min([*(one.reached for one in held[arm]), *(one.reached for one in departed if one.arm == arm)]) for arm in pair
    ]
    return [
        one if one.arm is None else one._replace(reached=max(one.reached, *starts))
        for one in departed
        if one.arm is None or one.left is None or one.left > max(starts)
    ]


def _archived(run: VersionRun) -> MembershipChange | None:
    """An archived run as one taken out: its results were there to read, and are not read here. When it was archived is not
    stored, so it is dated by its last result, and taken to have been compared; the count is a lower bound, since
    archiving it later may have left its version's other runs to be read alone. None for one that measured nothing."""
    if run.first is None or run.ended is None:
        return None
    return MembershipChange(
        run_id=run.id,
        change="left",
        at=run.ended.isoformat(),
        first_result_at=run.first.isoformat(),
        launch=run.launch,
    )


class _Launch(NamedTuple):
    """The launch one run came in.

    :ivar key: Its name, which the runs of a launch group share.
    :ivar committed: When it was decided: when the first of its runs was created; None where that cannot be ordered.
    """

    key: Hashable
    committed: datetime | None


class _HeldResult(NamedTuple):
    """One result reaching a contrast: its run, arm and case, when it was scored, when it reached the aspect (scored,
    or first held there after that), and the launch that brought it."""

    run_id: str
    arm: str
    case: str
    scored: datetime
    reached: datetime
    launch: Hashable


def _launches(runs: Mapping[str, EvalRun]) -> dict[str, _Launch]:
    """Which launch each run came in: its launch group's, decided when the first of them was created, or its own.

    A run stopped and taken up again (``EvalRun.lifetimes``) is still its one launch, whatever stopped it: it was sized
    before any of it was read, and nothing it feeds is called until it has finished.

    :param runs: The aspect's runs, by id.
    :return: Each run's launch, by run id.
    """
    begun: dict[str, list[datetime]] = {}
    for run in runs.values():
        if (at := ordered(run.created_at)) is not None:
            begun.setdefault(run.launch_group_id or run.id, []).append(at)
    return {
        run.id: _Launch(
            ("launch", run.launch_group_id or run.id),
            min(begun.get(run.launch_group_id or run.id, ()), default=None),
        )
        for run in runs.values()
    }


def _decisions(
    held: Sequence[_HeldResult], launches: Mapping[str, _Launch], departed: Sequence[datetime]
) -> dict[Hashable, Hashable]:
    """The decision to collect each launch belongs to, named by its first launch: one look's worth of evidence.

    A launch made before anything it could have been chosen by was there to see is the same decision as the launch
    before it, whenever its results are scored and whenever its runs join. So a launch belongs with the one before
    where, when it was made, that decision had brought

    - **no result of an arm the launch runs**: a candidate launched while its control is running is the other half of
      one comparison, and an arm launched again once it has results is that arm extended; and
    - **no change to what the test reads**: more trials of a case the launch's arm already holds, or any result while
      the arms share fewer than two cases, would have been one.

    Results are read as scored, not as joined: a run's own page shows them before it joins anything. A run since
    deleted is of no known arm, so a launch made after its first result is a decision of its own, as is one whose time
    cannot be ordered: what is not known is counted, never excused.

    :param held: The contrast's results.
    :param launches: Each run's launches.
    :param departed: When each run of its arms, or of no known arm, that has left for good first held a result.
    :return: Each launch's decision.
    """
    committed = {key: at for key, at in (launches[run_id] for run_id in {one.run_id for one in held})}
    arms: dict[Hashable, set[str]] = {}
    for one in held:
        arms.setdefault(one.launch, set()).add(one.arm)
    decided: dict[Hashable, Hashable] = {key: key for key in arms}
    latest: Hashable | None = None
    for launch in sorted(
        (key for key in arms if committed[key] is not None), key=lambda key: (committed[key], str(key))
    ):
        at = committed[launch]
        assert at is not None  # sorted over the ordered ones
        seen = [one for one in held if one.scored < at and one.launch != launch]
        brought = [one for one in seen if decided[one.launch] == latest]
        own = {one.case for one in seen if one.arm in arms[launch]}
        shared = own & {one.case for one in seen if one.arm not in arms[launch]}
        if (
            latest is None
            or any(one.arm in arms[launch] for one in brought)
            or (own and brought and (len(shared) < 2 or any(one.case in own for one in brought)))
            or any(first < at for first in departed)
        ):
            latest = launch
        decided[launch] = latest
    return decided


def _deliveries(
    held: Sequence[_HeldResult], decided: Mapping[Hashable, Hashable]
) -> list[tuple[datetime, str, str, Hashable]]:
    """Each result as :func:`~threetears.evals.analysis.significance.looks_taken` takes it: when it reached the
    contrast, its arm, its case, and its occasion.

    The occasion is the decision that collected it (:func:`_decisions`), except for a run that joined after its
    decision's evidence could be compared and had finished by then: it was left out with its results there to see, so
    putting it in is a look, at the write that did."""
    by_arm: dict[str, datetime] = {}
    by_decision: dict[Hashable, datetime] = {}
    last: dict[str, datetime] = {}
    for one in held:
        by_arm[one.arm] = min(one.reached, by_arm.get(one.arm, one.reached))
        decision = decided[one.launch]
        by_decision[decision] = min(one.reached, by_decision.get(decision, one.reached))
        last[one.run_id] = max(one.scored, last.get(one.run_id, one.scored))
    # When something of each decision could first be compared: once it reached the contrast and both arms held a result.
    readable = {decision: max(at, *by_arm.values()) for decision, at in by_decision.items()}
    return [
        (
            one.reached,
            one.arm,
            one.case,
            ("membership", one.reached)
            if one.scored < one.reached
            and one.reached > readable[decided[one.launch]]
            and last[one.run_id] <= readable[decided[one.launch]]
            else decided[one.launch],
        )
        for one in held
    ]


def _spells(run_id: str, membership: Sequence[MembershipChange]) -> list[tuple[datetime, datetime]]:
    """When the aspect held a run, each as its start and end: from the start of time where no joining is recorded
    before it left, to the end of time where it has not left. A change whose time cannot be ordered is passed over."""
    before, after = datetime.min.replace(tzinfo=UTC), datetime.max.replace(tzinfo=UTC)
    spells: list[tuple[datetime, datetime]] = []
    start: datetime | None = before
    for change in membership:
        if change.run_id != run_id or (at := ordered(change.at)) is None:
            continue
        if change.change == "joined":
            start = at
        elif start is not None:
            spells.append((start, at))
            start = None
    return [*spells, (start, after)] if start is not None else spells


def _recompositions(
    held: Sequence[_HeldResult],
    pair: tuple[str, str],
    gone: Sequence[MembershipChange],
    membership: Sequence[MembershipChange],
    departed: Sequence[_Departed],
    arms: Mapping[str, str],
) -> list[tuple[datetime, Hashable]]:
    """Each membership write that removed runs, or put removed ones back, and so left runs together that a contrast had
    not been read on before. Each is one more look; a run's first joining is counted by its results
    (:func:`_deliveries`).

    A write that leaves one arm alone leaves nothing to read, and one that restores runs read together before restores
    the same evidence, whose test comes out as it did (what was scored, or measured again, meanwhile is an occasion of
    its own). Where the arm of a run that has left for good is not known (it was deleted), what it was held with is taken
    as comparable, and its return as new.

    :param held: The contrast's results.
    :param pair: Its two arms.
    :param gone: The membership changes of runs no longer held that this contrast may have read, those that held no result
        left out.
    :param membership: The aspect's membership record.
    :param departed: Those runs, with when each one's evidence first reached the aspect.
    :param arms: The arm of each run no longer read, by id, where it is known.
    :return: Each such write's time and occasion.
    """
    began: dict[str, datetime] = {}
    arm_of: dict[str, str] = {}
    for one in held:
        began[one.run_id] = min(one.scored, began.get(one.run_id, one.scored))
        arm_of[one.run_id] = one.arm
    left = {change.run_id for change in gone}
    strangers = {run_id for run_id in left if run_id not in arms}
    arm_of |= {run_id: arms[run_id] for run_id in left if run_id in arms}
    began |= {
        change.run_id: at for change in gone if change.run_id in arms and (at := _first_result(change)) is not None
    }
    times = [min(one.reached for one in held if one.arm == arm) for arm in pair]
    first = min([max(times), *(one.reached for one in departed)])
    spells = {run_id: _spells(run_id, membership) for run_id in [*began, *sorted(strangers - began.keys())]}
    writes = {at for change in membership if (at := ordered(change.at)) is not None}

    def together(at: datetime, *, before: bool) -> frozenset[str]:
        """The runs holding evidence just before a write, or just after it."""
        return frozenset(
            run_id
            for run_id, spans in spells.items()
            if began.get(run_id, at) <= at
            and any((start < at <= end) if before else (start <= at < end) for start, end in spans)
        )

    read: set[frozenset[str]] = set()
    changed: list[tuple[datetime, Hashable]] = []
    for at in sorted(writes):
        was, now = together(at, before=True), together(at, before=False)
        if at > first:
            read.add(was)
        put_back = {run_id for run_id in now - was if spells[run_id][0][0] < at}
        comparable = bool(now & strangers) or {arm_of[run_id] for run_id in now if run_id in arm_of} == set(pair)
        if (was - now or put_back) and comparable and (now not in read or put_back & strangers):
            changed.append((at, ("membership", at)))
    return changed


def _one_look_and_nothing_else(looks: Looks) -> bool:
    """Whether the looks say nothing past one look: no plan stated (in time or late), no count known only as a lower
    bound, and one look counted (or, unrecorded, one change of the evidence). Such looks qualify no reading and raise
    nothing, so a bundle leaves them out and is written as it was before looks were counted."""
    if looks.planned is not None or looks.late_plan is not None or looks.lower_bound:
        return False
    return looks.taken == 1 if looks.recorded else looks.taken is None and (looks.evidence_changes or 0) <= 1


def aspect_tests(
    families: Iterable[ComparisonFamily], guardrails: GuardrailReadings, floor_contrasts: Iterable[FloorContrast]
) -> list[SeparationTest]:
    """The tests the aspect's readings are read by, sorted: each family comparison's and guardrail's interval basis,
    and each floor contrast's (a pass rate on the bounded test, a cost per reply on the t test).

    :param families: The aspect's comparison families.
    :param guardrails: Its guardrail checks.
    :param floor_contrasts: The readings its floors and rows read per case.
    :return: ``bounded``, ``t``, both or neither.
    """
    found: set[SeparationTest] = {
        basis
        for basis in (
            *(comparison.interval_basis for family in families for comparison in family.comparisons),
            *(check.interval_basis for check in guardrails.checks),
        )
        # The direction bet is fair however often it is read, so it owes nothing for its looks and names no test of theirs.
        if basis is not None and basis != "direction"
    }
    found |= {"bounded" if contrast.reading == "trial" else "t" for contrast in floor_contrasts}
    return sorted(found)


def _first_result(change: MembershipChange) -> datetime | None:
    """When a departed run's first result was scored; None for a join, or a departure that recorded none."""
    if change.change != "left" or change.first_result_at is None:
        return None
    return ordered(change.first_result_at)


class _Guardrail(NamedTuple):
    """What a guardrail check needs to know about its reading."""

    higher_is_better: bool
    #: The declared margin — a measure's ``materiality_threshold``, a judged dimension's from the campaign's
    #: ``guardrail_margins`` — or None when none is declared, which holds it at zero change. 0 is no such thing: it says
    #: the arm must never do worse (:func:`_never_check`).
    margin: float | None
    value_range: tuple[float, float] | None


def _guardrail_readings(
    catalog: dict[str, MetricDescriptor], measures_judged: list[JudgedMeasure], declared: AspectDesign | None
) -> dict[tuple[ReadingKind, str], _Guardrail]:
    """Every guardrail reading the bundle carries: the measures declared one and the boundary judged dimensions.

    A measure's margin is its declared ``materiality_threshold``, the one margin a measure has; a judged
    dimension's is the one the campaign declares for it (``AspectDesign.guardrail_margins``), and with none
    it is held at zero change.
    """
    judged_margins = {entry.dimension: entry.margin for entry in declared.guardrail_margins} if declared else {}
    readings: dict[tuple[ReadingKind, str], _Guardrail] = {
        ("measure", name): _Guardrail(
            descriptor.higher_is_better, descriptor.materiality_threshold, _measure_range(descriptor)
        )
        for name, descriptor in catalog.items()
        if descriptor.guardrail and descriptor.higher_is_better is not None
    }
    for measure in measures_judged:
        if measure.axis == "boundary":
            readings[("judged", measure.name)] = _Guardrail(
                measure.higher_is_better, judged_margins.get(measure.name), measure.value_range
            )
    return readings


def _contended_sides(
    reading: tuple[ComparisonReading, str],
    pair: tuple[CellKey, CellKey],
    catalog: Mapping[str, MetricDescriptor],
    contended: Collection[CellKey],
) -> tuple[str, ...]:
    """Which sides of a comparison on ``reading`` held latency read under concurrency: ``control``, ``arm``, both, none.

    Only a reading of elapsed time can have lost anything to the withholding, so any other reading names none.
    """
    if reading[0] != "measure" or reading[1] not in catalog or not is_latency_measure(catalog[reading[1]]):
        return ()
    return tuple(side for side, key in zip(("control", "arm"), pair, strict=True) if key in contended)


def _guardrail_decided(
    guardrail: _Guardrail,
    samples: tuple[list[float], list[float], bool],
    looks: int | None,
) -> GuardrailVerdict:
    """One guardrail decided on two samples and whether they are paired
    (:func:`~threetears.evals.analysis.stats.guardrail_decision`), a ``held`` read again on the interval a plan of
    ``looks`` looks holds it at."""
    a, b, paired = samples
    verdict = guardrail_decision(
        a,
        b,
        paired=paired,
        margin=guardrail.margin,
        higher_is_better=guardrail.higher_is_better,
        value_range=guardrail.value_range,
    )
    if verdict.decision != "held" or looks is None or looks <= 1 or guardrail.value_range is None:
        return verdict
    tighter = bounded_difference_interval(
        a, b, paired=paired, value_range=guardrail.value_range, confidence=looks_confidence(INTERVAL_LEVEL, looks)
    )
    cleared = (
        None
        if tighter is None
        else interval_clears(tighter, 0.0, margin=guardrail.margin, higher_is_better=guardrail.higher_is_better)
    )
    return GuardrailVerdict("held" if cleared else "undecided", tighter, verdict.basis)


class _Missing(NamedTuple):
    """One cell's trials a guardrail that must never get worse has no reading of, by case, beside those its counts hold as
    unread."""

    #: The trials the test setup lost.
    lost: Counter[str]
    #: The trials the arm failed on a case no arm answered: nothing says the reading does not apply to it.
    failed: Counter[str]
    #: The trials the cell's runs planned and hold no result of.
    unrun: Counter[str]


def _missing_on(
    reading: tuple[ReadingKind, str],
    members: Iterable[ResultView],
    unrun: Mapping[str, int],
    *,
    applying: Mapping[str, frozenset[tuple[ReadingKind, str]]],
    answered: Collection[str],
) -> _Missing:
    """The trials of a cell a reading was not read on that no count of it holds, on the cases it applies to and those no arm
    answered.

    :param reading: The reading.
    :param members: The cell's results.
    :param unrun: The trials its runs planned and hold no result of, by case.
    :param applying: What each case was read on, over every arm.
    :param answered: The cases some arm answered: one the reading is absent from there does not carry it.
    """

    lost: Counter[str] = Counter()
    failed: Counter[str] = Counter()

    def carried(case: str) -> bool:
        return reading in applying.get(case, frozenset())

    for one in members:
        case, outcome = one.test_case_id, classify_result(one)
        if outcome is ResultOutcome.OK or not (carried(case) or case not in answered):
            continue
        if outcome is ResultOutcome.INFRA_EXCLUDE:
            lost[case] += 1
        elif not carried(case):
            failed[case] += 1
    return _Missing(
        lost, failed, Counter({case: count for case, count in unrun.items() if carried(case) or case not in answered})
    )


def _last_answers(members: Iterable[ResultView]) -> list[ResultView]:
    """A quick comparison's results without each row that ran again and was answered since: the two are one trial."""
    rows = list(members)
    answered = {(row.test_case_id, row.k_iteration) for row in rows if not runs_again(row)}
    return [row for row in rows if not runs_again(row) or (row.test_case_id, row.k_iteration) not in answered]


def _cases_read(
    read: _CellReads, reading: tuple[ReadingKind, str], unread: Mapping[str, int], ends: tuple[float, float] | None
) -> CasesRead:
    """One cell's cases on a reading, with each trial that gave none (``unread``, by case) at the reading's worst and at its
    best (``ends``); where no range is declared nothing bounds them, so a case with one has neither."""
    values, observed = read.values.get(reading, {}), read.observed.get(reading, {})

    def counting(end: float | None) -> dict[str, float]:
        return {
            case: (value * observed[case] + (end or 0.0) * unread[case]) / (observed[case] + unread[case])
            if unread.get(case)
            else value
            for case, value in values.items()
            if end is not None or not unread.get(case)
        }

    worst, best = (None, None) if ends is None else ends
    return CasesRead(values, counting(worst), counting(best))


def _withheld_time_said(contended: Sequence[str]) -> str:
    """Why a guardrail on elapsed time was not read: the time was withheld from the sides named."""
    return (
        f"the {' and the '.join(contended)}'s latency was read while other cells or runs executed beside it, "
        "so it is withheld and the guardrail could not be checked on it (`latency_contended`)"
    )


def _absent_side_said(control: Collection[float], contrast: Collection[float], contended: Sequence[str]) -> str | None:
    """Why a guardrail was not read at all: a side with no value of it, its latency withheld among them. None where both
    hold one, and none was withheld from a side with fewer than two."""
    if contended and (len(control) < 2 or len(contrast) < 2):
        return _withheld_time_said(contended)
    if not contrast:
        return "the arm carries no value of it, so it was not checked against the control"
    if not control:
        return "the control carries no value of it, so the arm could not be checked against one"
    return None


def _each_total(control: Counter[str], contrast: Counter[str]) -> tuple[int, int]:
    """How many of the control's trials, and of the arm's."""
    return control.total(), contrast.total()


def _never_check(
    reading: tuple[ReadingKind, str],
    guardrail: _Guardrail,
    control: tuple[CellKey, _CellReads],
    contrast: tuple[CellKey, _CellReads],
    *,
    missing: tuple[_Missing, _Missing],
    contended: tuple[str, ...],
    waits_on: tuple[bool, bool],
) -> GuardrailCheck:
    """Decide one guardrail the arm must never do worse on, its margin declared as 0, by counting cases
    (:class:`~threetears.evals.kernel.surface.GuardrailCount`): owner ruling, 2026-12-26.

    One case it did worse on breaches it, with no allowance for luck, unless a trial with no reading there could undo that:
    one lost, failed or never run. It is held only where every trial the runs planned was read, on every case of both arms;
    otherwise it is undecided, and says what was not read. No plan of looks moves it: a count makes no test at each look, and
    the bound beside a hold is right at every one of them (:func:`~threetears.evals.analysis.stats.unseen_share`).
    """
    (control_key, ours), (contrast_key, theirs) = control, contrast
    ends = guardrail.value_range
    if ends is not None and not guardrail.higher_is_better:
        ends = ends[1], ends[0]
    held_unread = [
        Counter(counts.unknown if (counts := side.counts.get(reading)) else side.left_out.get(reading, {}))
        for side in (ours, theirs)
    ]
    ran = [
        Counter(side.observed.get(reading, {})) + unread + gone.failed + gone.lost
        for side, unread, gone in zip((ours, theirs), held_unread, missing, strict=True)
    ]
    read = [
        _cases_read(side, reading, unread + gone.lost + gone.unrun, ends)
        for side, unread, gone in zip((ours, theirs), held_unread, missing, strict=True)
    ]
    a, b, paired = _test_samples(dict(read[0].values), dict(read[1].values))
    shared = read[0].values.keys() & read[1].values.keys()
    apart = read[0].values.keys() ^ read[1].values.keys()
    worse = cases_worse(*read, higher_is_better=guardrail.higher_is_better)
    reason = None
    if not worse.shown:
        if contended:
            reason = _withheld_time_said(contended)
        elif len(shared) < 2 and not worse.in_doubt:
            reason = _absent_side_said(a, b, ()) or (
                f"the two were read on {'only one case' if shared else 'no case'} in common, too few to say"
            )
        elif apart or any(any(gone) for gone in missing) or any(held_unread):
            reason = cases_unread_said(
                "the control",
                "the arm",
                unread=_each_total(held_unread[0] + missing[0].failed, held_unread[1] + missing[1].failed),
                lost=_each_total(missing[0].lost, missing[1].lost),
                unrun=_each_total(missing[0].unrun, missing[1].unrun),
                planned=_each_total(ran[0] + missing[0].unrun, ran[1] + missing[1].unrun),
                waits_on=waits_on,
                apart=len(apart),
            )
        elif any(waits_on):
            reason = unfinished_said("the control", "the arm", waits_on=waits_on)
    decision: GuardrailDecision = "breached" if worse.shown else "held" if reason is None else "undecided"
    tries = _each_total(*(Counter({case: side[case] for case in shared}) for side in ran))

    def cell(key: CellKey, side: _CellReads, values: list[float], count: int) -> GuardrailCell:
        bounded = side.counts.get(reading) is not None
        return GuardrailCell(
            variant_key=key[0],
            apparatus_class_id=key[1],
            n_cases=len(values),
            mean=sum(values) / len(values) if values else None,
            n_unread=count if bounded else 0,
            n_unread_left_out=0 if bounded else count,
        )

    cells = cell(control_key, ours, a, held_unread[0].total()), cell(contrast_key, theirs, b, held_unread[1].total())
    return GuardrailCheck(
        reading=reading[0],
        name=reading[1],
        higher_is_better=guardrail.higher_is_better,
        control=cells[0],
        contrast=cells[1],
        test="paired" if paired else None,
        delta=None if cells[0].mean is None or cells[1].mean is None else cells[1].mean - cells[0].mean,
        margin=0.0,
        margin_declared=True,
        decision=decision,
        undecided_reason=reason,
        count=GuardrailCount(
            cases=len(shared),
            worse=len(worse.shown),
            worse_case=next(iter(worse.shown), None),
            in_doubt=len(worse.in_doubt),
            in_doubt_case=next(iter(worse.in_doubt), None),
            could_be_worse=unseen_share(len(shared)) if decision == "held" else None,
            control_short=None
            if ends is None
            else cases_short(
                (read[0].values[case] for case in shared), ends[1], higher_is_better=guardrail.higher_is_better
            ),
            tries=tries if tries[0] != tries[1] else None,
        ),
    )


def _guardrail_check(
    reading: tuple[ReadingKind, str],
    guardrail: _Guardrail,
    control: tuple[CellKey, dict[str, float]],
    contrast: tuple[CellKey, dict[str, float]],
    *,
    counts: tuple[ReadingCounts | None, ReadingCounts | None] = (None, None),
    left_out: tuple[int, int] | None = None,
    failed: tuple[int, int] = (0, 0),
    contended: tuple[str, ...] = (),
    looks: int | None = None,
    waits_on: tuple[bool, bool] = (False, False),
) -> GuardrailCheck:
    """Decide one guardrail for one arm against the control under one rig (:func:`~threetears.evals.analysis.stats.guardrail_decision`).

    ``held`` is a claim of safety made at every look, so under a plan of ``looks`` looks it is read on the bounded
    interval at :func:`~threetears.evals.analysis.significance.looks_confidence`, which holds its tail over all of them
    where their sizes were fixed before the data (over planner-sized extends, not shown: no held row is measured);
    a held the tighter interval does not clear is undecided, and the check carries that interval. A breach still warns
    at the nominal level at every look.

    **Where some trials were not read on it** (``counts``), it is held, or breached, only whichever way they went
    (:func:`~threetears.evals.analysis.stats.guardrail_whichever_way`). On a reading that declares no range nothing
    bounds them: it is decided on the trials left, and the check says how many that leaves out (``left_out``). A breach
    favours the control, so it is not called where the control ``failed`` some of those.

    **While a run it reads has not finished** (``waits_on``) it is not held. A breach still warns.

    The samples are the ones a comparison on the same reading would read (:func:`_test_samples`), so a
    guardrail and a comparison never disagree about which cases were compared. An undecided check says
    why, in words that point at the remedy: more cases for a thin side, a declared range for a reading
    that declares none (it is never read ``held`` without one), the unread trials where they alone keep it open, and for
    a straddling interval the line it straddles.
    """
    (control_key, control_values), (contrast_key, contrast_values) = control, contrast
    a, b, paired = _test_samples(control_values, contrast_values)
    ours, theirs = counts
    unread = None if ours is None or theirs is None else unknown_passes_of(ours, theirs)
    verdict, held_open = guardrail_whichever_way(
        lambda samples: _guardrail_decided(guardrail, samples, looks), (a, b, paired), counts
    )
    mean_a = sum(a) / len(a) if a else None
    mean_b = sum(b) / len(b) if b else None
    margin = guardrail.margin or 0.0
    reason = None
    uncalled = verdict.decision == "breached" and failed[0] > 0
    if uncalled:
        verdict = verdict._replace(decision="undecided", interval=None, basis=None)
        reason = unread_trials_said(0, sum(left_out or ()), sum(failed))
    elif verdict.decision == "held" and any(waits_on):
        verdict = verdict._replace(decision="undecided")
        reason = unfinished_said("the control", "the arm", waits_on=waits_on)
    elif verdict.decision == "undecided":
        absent = _absent_side_said(a, b, contended)
        if absent is not None:
            reason = absent
        elif len(a) < 2 or len(b) < 2:
            reason = "fewer than two cases carry it on a side, so no interval on the difference exists"
        elif verdict.refusal is not None:
            reason = verdict.refusal
        elif held_open and unread is not None:
            reason = unknown_passes_said(
                "the control",
                "the arm",
                unknown=(unread.control, unread.contrast),
                ran=(unread.control_ran, unread.contrast_ran),
            )
        elif verdict.interval is None:
            reason = (
                "every shared case moved by the same amount, so a t interval has no width; "
                if paired
                else "each side's values are constant, so a t interval has no width; "
            ) + GUARDRAIL_HELD_NEEDS_RANGE
        else:
            line = -margin if guardrail.higher_is_better else margin
            reason = (
                f"the interval on the difference, [{format_number(verdict.interval[0])}, "
                f"{format_number(verdict.interval[1])}], reaches both sides of {format_number(line)}"
                + (" (the declared margin)" if guardrail.margin else " (no change: no margin is declared)")
                + ", so the arm is shown neither within it nor beyond it"
            )
    return GuardrailCheck(
        reading=reading[0],
        name=reading[1],
        higher_is_better=guardrail.higher_is_better,
        control=GuardrailCell(
            variant_key=control_key[0],
            apparatus_class_id=control_key[1],
            n_cases=len(a),
            mean=mean_a,
            n_unread=0 if unread is None else unread.control,
            n_unread_left_out=0 if left_out is None else left_out[0],
            n_failed_left_out=failed[0] if uncalled else 0,
        ),
        contrast=GuardrailCell(
            variant_key=contrast_key[0],
            apparatus_class_id=contrast_key[1],
            n_cases=len(b),
            mean=mean_b,
            n_unread=0 if unread is None else unread.contrast,
            n_unread_left_out=0 if left_out is None else left_out[1],
            n_failed_left_out=failed[1] if uncalled else 0,
        ),
        test=("paired" if paired else "unpaired") if verdict.interval is not None else None,
        delta=None if mean_a is None or mean_b is None else mean_b - mean_a,
        interval=verdict.interval,
        interval_basis=verdict.basis,
        margin=margin,
        margin_declared=guardrail.margin is not None,
        decision=verdict.decision,
        undecided_reason=reason,
    )


def _guardrails_of(
    readings: dict[tuple[ReadingKind, str], _Guardrail],
    checks: list[GuardrailCheck],
    *,
    withheld: str | None = None,
) -> GuardrailReadings:
    """The bundle's guardrail section, from the readings that are guardrails and the checks run on them."""
    return GuardrailReadings(
        measures=sorted(name for kind, name in readings if kind == "measure"),
        dimensions=sorted(name for kind, name in readings if kind == "judged"),
        checks=checks,
        withheld=withheld,
    )


__all__ = [
    "LATE_QUESTION_SENTENCE",
    "REREAD_SENTENCE",
    "RESTART_SENTENCE",
    "PlanningReading",
    "IdenticalArmsReadings",
    "unread_ends",
    "unknown_passes_of",
    "identical_arms_family",
    "identical_arms_readings",
    "described_measures",
    "tested_together",
    "multiple_comparisons",
    "late_question_said",
    "read_by_bet",
    "undo_lowering_ignored",
    "planning_readings",
    "question_margin",
    "reading_range",
    "reading_scope",
    "aspect_looks",
    "aspect_tests",
    "Undecided",
    "rate_luck",
    "called_nothing",
    "called_together",
]
