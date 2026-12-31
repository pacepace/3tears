"""The read lenses as operations: a scope's pivot, its history, its export, two runs compared and bisected, and a
launch's estimated cost.

Each binds one lens of :mod:`threetears.evals.analysis` to the host — its store, its run listing and its
vocabulary — and returns the lens's own typed result, so a CLI, an MCP action and a REST route read one
shape. The computation is the lens's; nothing here re-derives an answer.

A launch estimate prices what :func:`~threetears.evals.ops.run_launch` would run from the same
arguments, by the launch's own rule: each arm planned by its kind and priced through the host's
``launch_pricer`` (:func:`~threetears.evals.run.quote_launch`).

Each result's text is here too (:func:`pivot_text`, :func:`history_text`, :func:`estimate_text`,
:func:`export_text`, :func:`runs_compared_text`, :func:`runs_bisected_text`), for the reason :meth:`~threetears.evals.analysis.EvalSummary.render` sits with the
summary: every surface — an action, a command line — shows one rendering, and each carries the
caveats its model carries (what was left out, which runs came up short) rather than the numbers alone.
"""

from __future__ import annotations

import math

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

from datetime import UTC, datetime
from functools import partial
from types import MappingProxyType

from typing import Any, Literal

from pydantic import Field, TypeAdapter, ValidationError


from threetears.evals.kernel.offload import run_blocking
from threetears.evals.analysis import reads as read_tier
from threetears.evals.analysis.reads import (
    RunLister,
    bisect_runs,
    compare_two_runs,
    export_cursor,
    export_results,
    frontier,
    history,
    hold_to_read_budget,
    pivot,
)

from threetears.evals.analysis.report.forms import PageForms

from threetears.evals.analysis.bundle.comparisons import PlanningReading, planning_readings
from threetears.evals.analysis.bundle.observations import measure_definition_levels
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.bundle.trials import read_trial
from threetears.evals.analysis.separation import reading_detectable_gap, row_level, shown_gap
from threetears.evals.kernel.scoring import PassStandard, measure_catalog_of

from threetears.evals.analysis.stats import (
    DETECTABLE_POWER,
    INTERVAL_LEVEL,
    SIGNIFICANCE_ALPHA,
    equivalence_untested_reason,
    paired_case_variance,
    paired_detectable_difference,
    variance_components,
)

from threetears.evals.analysis.measurement_windows import measurement_window, measurement_window_disclosure
from threetears.evals.analysis.cassette_mode import cassette_mode_disclosure
from threetears.evals.analysis.lenses.cost_estimate import (
    BORROWED_PREDICTION_METHOD,
    COST_BAND_SAFETY_MARGIN,
    COST_ESTIMATE_MIN_BASIS,
    BorrowedCost,
    CostObservation,
    compute_borrowed_cost,
    compute_estimate_cost,
)
from threetears.evals.analysis.significance import format_significance, look_parts, looks_confidence, read_share
from threetears.evals.analysis.completeness import completeness_disclosure

from threetears.evals.analysis.lenses.cost_estimate import CostEstimate, CostEstimateCell, PlannedCost, PredictedValue
from threetears.evals.analysis.lenses.pivot import PivotTable
from threetears.evals.analysis.lenses.frontier import FrontierResult
from threetears.evals.analysis.lenses.history import HistoryResult
from threetears.evals.analysis.lenses.export import ScoreExport

from threetears.evals.schema.base import EvalBaseModel

from threetears.evals.kernel.campaign import ReadingKind

from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError

from threetears.evals.kernel.host import DEFAULT_PASS_THRESHOLD, EvalHost, HostProfile
from threetears.evals.kernel.host.bars import pass_threshold_label

from threetears.evals.kernel.metrics import describe_reported_measure, holds_host_measure, measure_title, reads_as_rate
from threetears.evals.kernel.text_block import under

from threetears.evals.schema.models import EvalRun, EvalTemplate, RubricScale, SpendMode, first_setup_settings
from threetears.evals.schema.store_port import GroupMeasure


from threetears.evals.kernel.scoring import CompositeBasis, claim_cuts, claim_definitions

from threetears.evals.ops.host import OpsHost

from threetears.evals.ops.runs import LaunchArguments

from threetears.evals.run.launch import ArmOutcome, ArmPrice, ArmQuote, ArmVerdict, LaunchPricer, quote_launch

from threetears.evals.run.reads import list_runs

from threetears.evals.analysis.lens_text import exclusion_lines
from threetears.evals.kernel.remedies import FIND_RUN, FIND_TEMPLATE
from threetears.evals.kernel.run_pages import RUN_RESULTS_PAGE, iter_run_results
from threetears.evals.kernel.result_reading import ResultView


def _lister(host: EvalHost) -> RunLister:
    """The host's run listing, in the shape a lens takes it."""

    def listed(scope_id: str, **kwargs: Any) -> list[EvalRun]:
        return list_runs(host, scope_id, **kwargs)

    return listed


def read_predicted_cost(
    predicted_cost: CostEstimate | LaunchEstimate | Mapping[str, Any],
) -> CostEstimate | LaunchEstimate:
    """``predicted_cost`` read as exactly one of the two estimates, each of which forbids the other's fields, never
    sniffed: :func:`scope_pivot`'s rule over it, which ``scope_pivot``'s parameters hold too.

    :raises ValidationFailedError: It is neither a launch estimate nor a cost estimate.
    """
    try:
        return _PREDICTED_COST.validate_python(
            predicted_cost if isinstance(predicted_cost, Mapping) else predicted_cost.model_dump(mode="json")
        )
    except ValidationError as e:
        raise ValidationFailedError(
            f"predicted_cost is neither a launch estimate nor a cost estimate: {e}",
            remedy="pass a launch_estimate answer, or a cost estimate of planned arms",
        ) from e


def refuse_launched_runs_without_an_estimate(predicted_cost: object, launched_run_ids: Sequence[str] | None) -> None:
    """Refuse an estimate's launched runs named with no estimate to set them against: :func:`scope_pivot`'s rule over
    its arguments, which ``scope_pivot``'s parameters hold too.

    :raises ValidationFailedError: ``launched_run_ids`` names runs and ``predicted_cost`` is None.
    """
    if predicted_cost is None and launched_run_ids:
        raise ValidationFailedError(
            "launched_run_ids names the runs an estimate's launch made, and no predicted_cost was given to set "
            "them against",
            remedy="pass the launch's estimate as predicted_cost beside them, or drop launched_run_ids",
        )


def scope_pivot(
    host: EvalHost,
    scope_id: str,
    *,
    row_factor: str,
    column_factor: str,
    metric: str | None = None,
    weighting: str | None = None,
    subject_id: str | None = None,
    status: str | None = "completed",
    predicted_cost: CostEstimate | LaunchEstimate | Mapping[str, Any] | None = None,
    launched_run_ids: Sequence[str] = (),
) -> PivotTable:
    """One measure over the scope's observations, aggregated over two coordinates.

    :param host: The host whose store and vocabulary are read.
    :param scope_id: The scope.
    :param row_factor: The coordinate the rows are.
    :param column_factor: The coordinate the columns are.
    :param metric: The measure; ``None`` or blank takes the composite.
    :param weighting: The aggregation weighting; ``None`` or blank takes the disclosed default.
    :param subject_id: Only this subject's observations; required to pivot a judged measure over many.
    :param status: Only runs with this status; ``"all"`` reads every run.
    :param predicted_cost: The estimate made before these runs, whose predictions a cost pivot sets beside
        each planned cell's observed cost: a :class:`LaunchEstimate` (:func:`launch_estimate`'s, each priced
        arm's prediction) or an analysis :class:`~threetears.evals.analysis.lenses.cost_estimate.CostEstimate` — the
        model, or its JSON form as a caller across a wire holds it.
    :param launched_run_ids: The runs the estimated launch made, once it has. Each cell beside a prediction then
        says how many of its observations came from other runs (``PivotCell.n_unplanned``) — the history
        the prediction was drawn from among them. Refused without ``predicted_cost``.
    :return: The table.
    :raises ValidationFailedError: The pivot cannot be answered honestly — see
        :func:`~threetears.evals.analysis.pivot` — or ``predicted_cost`` is neither estimate, or the scope is past
        :data:`~threetears.evals.analysis.reads.PIVOT_READ_BUDGET` and ``subject_id`` does not narrow it to runs that fit.
    """
    refuse_launched_runs_without_an_estimate(predicted_cost, launched_run_ids)
    plan: list[PlannedCost] | None = None
    if predicted_cost is not None:
        plan = read_predicted_cost(predicted_cost).planned_costs(launched_run_ids)
    return pivot(
        host.storage,
        scope_id,
        list_runs=_lister(host),
        row_factor=row_factor,
        column_factor=column_factor,
        metric=metric,
        weighting=weighting,
        subject_id=subject_id,
        status=status,
        predicted_cost=plan,
        profile=host.profile,
    )


def scope_history(
    host: EvalHost,
    scope_id: str,
    *,
    metric: str | None = None,
    min_absolute_change: float = 0.0,
    min_relative_change: float = 0.0,
    subject_id: str | None = None,
    status: str | None = "completed",
    rubric_dimensions: Mapping[str, RubricScale] | None = None,
) -> HistoryResult:
    """One measure over time for each contestant in the scope, with its regressions flagged.

    :param host: The host whose store and vocabulary are read.
    :param scope_id: The scope.
    :param metric: The measure: the composite, spend, latency, a judged axis, a numeric measure the host
        declares (a quick-path scorer's name), or a judged rubric dimension by its name; ``None`` or blank takes the
        composite.
    :param min_absolute_change: The smallest move a regression flag counts, in the measure's unit.
    :param min_relative_change: The smallest move relative to the baseline a flag counts, as a fraction.
    :param subject_id: Only this subject's observations.
    :param status: Only runs with this status; ``"all"`` reads every run.
    :param rubric_dimensions: Judged dimensions ``metric`` may name beside those the scope's results were scored on,
        with the scale each is answered on: a template's rubric, for a dimension no result is scored on yet.
    :return: The series.
    :raises ValidationFailedError: The metric cannot be seriesed, or the status is no run's, or the scope is past
        :data:`~threetears.evals.analysis.reads.READING_BUDGET` and ``subject_id`` does not narrow it to runs that fit.
    """
    return history(
        host.storage,
        scope_id,
        list_runs=_lister(host),
        metric=metric,
        min_absolute_change=min_absolute_change,
        min_relative_change=min_relative_change,
        subject_id=subject_id,
        status=status,
        profile=host.profile,
        rubric_dimensions=rubric_dimensions,
    )


def scope_frontier(
    host: EvalHost,
    scope_id: str,
    *,
    bar: float | str | None = None,
    subject_id: str | None = None,
    status: str | None = "completed",
) -> FrontierResult:
    """Each subject's variants ranked on quality, cost and latency, and the cheapest that clears ``bar``.

    The frontier lens (:func:`~threetears.evals.analysis.frontier`) over the host's runs, read against the host's
    sweepables so each point names what its runs set away from production. An eval comparing arms
    files every arm under one subject, so its arms (models among them) are one frontier.

    :param host: The host whose store and vocabulary are read.
    :param scope_id: The scope.
    :param bar: The pass^k each variant must clear, in ``[0, 1]``; ``None`` or blank ranks without a verdict.
    :param subject_id: Only this subject's variants; what the others count as is
        :func:`~threetears.evals.analysis.frontier`'s ``subject_id`` (filtered out, or, past the read budget, unread).
    :param status: Only runs with this status; ``"all"`` ranks every run.
    :return: The frontier.
    :raises ValidationFailedError: The bar is not a number in ``[0, 1]``, or the status is no run's, or the scope is
        past :data:`~threetears.evals.analysis.reads.READING_BUDGET` and ``subject_id`` does not narrow it to runs
        that fit.
    """
    return FrontierResult.model_validate(
        frontier(
            host.storage,
            scope_id,
            list_runs=_lister(host),
            bar=bar,
            subject_id=subject_id,
            status=status,
            profile=host.profile,
        )
    )


def refuse_an_export_start_no_page_has(
    run_ids: Sequence[str] | None, after_run_id: str | None, after_case_id: str | None
) -> None:
    """Refuse a page start no page of the export has: :func:`scope_export`'s rule over its arguments
    (:func:`~threetears.evals.analysis.export_results`), which ``scope_export``'s parameters hold too.

    :raises ValidationFailedError: A case to start after with no run; or a run that is not one of the runs named.
    """
    export_cursor(run_ids, after_run_id, after_case_id)


def scope_export(
    host: EvalHost,
    scope_id: str,
    *,
    format: str | None = None,
    status: str | None = "completed",
    run_ids: list[str] | None = None,
    after_run_id: str | None = None,
    after_case_id: str | None = None,
) -> ScoreExport:
    """The scope's observations as flat rows, in CSV or JSON, for analysis elsewhere, a page at a time when large.

    A scope whose runs' matrices hold more than :data:`~threetears.evals.analysis.EXPORT_PAGE_RESULTS` results is
    exported in pages of whole runs, oldest first, and a run past it in pages of its cases: each page's
    ``page.next_after_run_id`` is the ``after_run_id`` of the next, and its ``page.next_after_case_id`` the
    ``after_case_id`` (:func:`~threetears.evals.analysis.export_results`).

    :param host: The host whose store and vocabulary are read.
    :param scope_id: The scope.
    :param format: ``"csv"`` (the default) or ``"json"``.
    :param status: Only runs with this status; ``"all"`` exports every run.
    :param run_ids: Only these runs — archived ones included, since they were named. Runs whose results would pass
        the ceiling are paged as the scope is, the pages holding them alone; one past it is paged by its cases.
    :param after_run_id: The previous page's ``page.next_after_run_id``; ``None`` reads the first page.
    :param after_case_id: The previous page's ``page.next_after_case_id``; ``None`` starts at the run after
        ``after_run_id``.
    :return: The export.
    :raises ValidationFailedError: The format is not one there is, the status is no run's, ``after_run_id`` is no run
        in the scope or is given with ``run_ids`` that do not name it, or ``after_case_id`` is given alone or is no
        case of that run.
    """
    return export_results(
        host.storage,
        scope_id,
        list_runs=_lister(host),
        fmt=format,
        status=status,
        run_ids=run_ids,
        after_run_id=after_run_id,
        after_case_id=after_case_id,
        profile=host.profile,
    )


class RunsCompared(EvalBaseModel):
    """One run's arm against another's, with what either run could not deliver said beside the numbers.

    ``comparison`` is the lens's own answer (:func:`~threetears.evals.analysis.reads.compare_two_runs`), carried
    whole: this operation adds what a head-to-head needs beside it and re-derives none of it. A delta between a
    run that delivered one of its five cells and a complete one is a comparison of two different populations,
    so each short run's sentence is carried with it, as it is on every other comparison surface.
    """

    baseline_run_id: str = Field(description="The run read as the baseline (A).")
    candidate_run_id: str = Field(description="The run read against it (B).")
    comparison: dict[str, Any] = Field(
        description=(
            "The two-run lens's answer: `comparison_basis` (whether the runs share a template, not the test's basis), "
            "`composite_comparability` (why the deltas are withheld: across subjects, a side split on a coordinate of "
            "its identity, or the two read under different definitions), `comparison.arm` (each "
            "arm's model and the models its responses named as having answered it, pass^k at one shared depth and mean composite, their deltas, whether the samples were "
            "paired and over how many cases, Hedges' g, p and the verdict), `comparison.per_template` and each "
            "run's `subject_detail_{a,b}`."
        )
    )
    completeness_disclosures: dict[str, str] = Field(
        description=(
            "Run id -> the sentence for each of the two runs that delivered less than its matrix; empty when both "
            "are whole. A run absent from it is not asserted complete: one carrying no completeness record has "
            "nothing to disclose either way."
        )
    )
    measurement_window_disclosure: str | None = Field(
        description="When the two runs were measured over spans that do not overlap, the sentence saying so; None "
        "when they overlap or either produced no result to date a span from."
    )
    cassette_mode_disclosure: str | None = Field(
        description="When the two runs recorded different cassette modes (one replayed what the other measured "
        "live), the sentence saying so; None when they recorded the same."
    )


def runs_compare(host: EvalHost, baseline_run_id: str, candidate_run_id: str, scope_id: str) -> RunsCompared:
    """Compare two runs' arms, with each run's completeness, clock and cassette disclosures beside the numbers.

    The comparison is :func:`~threetears.evals.analysis.reads.compare_two_runs`'s, read under the engine's
    default pass threshold; the disclosures are the ones every other comparison surface carries, computed by the
    same helpers.

    :param host: The host whose store is read.
    :param baseline_run_id: The run read as the baseline.
    :param candidate_run_id: The run read against it.
    :param scope_id: The scope both runs live in.
    :return: The comparison and its disclosures.
    :raises NotFoundError: Either run is not in the scope.
    """
    storage = host.storage

    def template(template_id: str) -> EvalTemplate:
        found = storage.load_template(template_id, scope_id)
        if found is None:
            raise NotFoundError("template", template_id, remedy=FIND_TEMPLATE)
        return found

    def subject_detail(run: EvalRun) -> dict[str, dict[str, Any]]:
        snapshot = run.subject_snapshot
        return {snapshot.subject_id: snapshot.model_dump(mode="json", include={"subject_label", "components"})}

    comparison = compare_two_runs(
        storage,
        baseline_run_id,
        candidate_run_id,
        scope_id,
        load_template=template,
        subject_detail=subject_detail,
        profile=host.profile,
    )
    runs, completeness, window = _pair_disclosures(host, baseline_run_id, candidate_run_id, scope_id)
    return RunsCompared(
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        comparison=comparison,
        completeness_disclosures=completeness,
        measurement_window_disclosure=window,
        cassette_mode_disclosure=cassette_mode_disclosure({run.id: run.cassette_mode for run in runs}),
    )


def _pair_disclosures(
    host: EvalHost, baseline_run_id: str, candidate_run_id: str, scope_id: str
) -> tuple[list[EvalRun], dict[str, str], str | None]:
    """Two runs read side by side: both runs, each short run's completeness sentence, and the clock sentence.

    Called after the lens, which has already refused a missing run; the refusal here keeps the type honest.
    """
    storage = host.storage
    runs: list[EvalRun] = []
    for run_id in (baseline_run_id, candidate_run_id):
        run = storage.load_eval_run(run_id, scope_id)
        if run is None:
            raise NotFoundError("run", run_id, remedy=FIND_RUN)
        runs.append(run)
    windows = [
        window
        for run in runs
        # When each result was stored is on its key, so the window reads the run's keys and none of its results.
        if (window := measurement_window(run.id, storage.query_eval_result_keys_by_run(run.id, scope_id))) is not None
    ]
    completeness = {
        run.id: sentence for run in runs if (sentence := completeness_disclosure(run.completeness)) is not None
    }
    return runs, completeness, measurement_window_disclosure(windows)


class RunsBisected(EvalBaseModel):
    """Which versioned inputs differ between two runs, with what either run could not deliver said beside them.

    The split is :func:`~threetears.evals.analysis.reads.bisect_runs`'s, carried whole (#621). It answers what
    neither a pivot nor the analysis bundle does: a pivot aggregates scores over coordinates a reader names, and
    the bundle's confound scan reads only a campaign's runs and only its apparatus. Two runs a history step
    flagged, in no campaign together, are read here input by input. A run that delivered less than its matrix
    observed its per-result inputs over fewer results, so its sentence is carried, as on every comparison surface.
    """

    baseline_run_id: str = Field(description="The run read as the baseline (A).")
    candidate_run_id: str = Field(description="The run read against it (B).")
    differs: list[str] = Field(description="The inputs the two runs recorded at different values.")
    same: list[str] = Field(description="The inputs both runs recorded at one value.")
    unknown: list[str] = Field(
        description="The inputs whose comparison cannot be decided because one run or both recorded nothing for it: "
        "neither a difference nor an agreement."
    )
    details: dict[str, dict[str, Any]] = Field(
        description="Input name -> `{a, b}`, each run's value for it as compared. An input only one run carried "
        "reads `(not carried by this run)` on the other side; a rig seat one run did not have reads as a level."
    )
    completeness_disclosures: dict[str, str] = Field(
        description=(
            "Run id -> the sentence for each of the two runs that delivered less than its matrix; empty when both "
            "are whole. A run absent from it is not asserted complete: one carrying no completeness record has "
            "nothing to disclose either way."
        )
    )
    measurement_window_disclosure: str | None = Field(
        description="When the two runs were measured over spans that do not overlap, the sentence saying so, as a "
        "fact: runs measured apart are one experiment while nothing that decides their result changed. None when they "
        "overlap or either produced no result to date a span from."
    )


def runs_bisect(host: EvalHost, baseline_run_id: str, candidate_run_id: str, scope_id: str) -> RunsBisected:
    """Split two runs' versioned inputs into those that differ, agree and cannot be decided, with each disclosure.

    :param host: The host whose store and sweepable declarations are read.
    :param baseline_run_id: The run read as the baseline.
    :param candidate_run_id: The run read against it.
    :param scope_id: The scope both runs live in.
    :return: The split and its disclosures.
    :raises NotFoundError: Either run is not in the scope.
    """
    split = bisect_runs(host.storage, baseline_run_id, candidate_run_id, scope_id, profile=host.profile)
    _, completeness, window = _pair_disclosures(host, baseline_run_id, candidate_run_id, scope_id)
    return RunsBisected(
        baseline_run_id=baseline_run_id,
        candidate_run_id=candidate_run_id,
        differs=split["differs"],
        same=split["same"],
        unknown=split["unknown"],
        details=split["details"],
        completeness_disclosures=completeness,
        measurement_window_disclosure=window,
    )


class ArmEstimate(EvalBaseModel):
    """One arm of a launch estimate: what its kind planned, what the host's pricer predicted, and what the launch would
    do.

    :ivar described: The arm, as the launch's refusal names it.
    :ivar candidate_model: The model it runs on — its plan's, or the one named when its kind plans nothing
        (``None`` there for an arm on the kind's unnamed default).
    :ivar case_count: The cases its plan bounds it to (or the hypothetical count the estimate was asked for);
        ``None`` when its kind plans nothing.
    :ivar case_source: ``stored`` for an arm over the template's stored cases, ``generated`` for one whose cases
        its launch generates.
    :ivar n_observations: ``case_count × k_runs``, the observations it would make; ``None`` with no plan.
    :ivar predicted_usd: The arm's cap figure, what the launch checks its cap against — at least a range pricer's
        upper end, and for ``history_launch_pricer`` the greater of that end and the central estimate plus its 3%
        safety margin — or ``None`` when nothing predicts it (unknown, never $0).
    :ivar central_usd: A range pricer's central estimate, never held to the cap; ``None`` for a single figure.
    :ivar low_usd: A range pricer's lower end; ``None`` otherwise.
    :ivar band_high_usd: A range pricer's upper end as its evidence computed it, where ``predicted_usd`` may stand
        above it by a safety margin (:attr:`~threetears.evals.run.ArmPrice.band_high_usd`); ``None`` otherwise.
    :ivar method_id: The estimator, or ``None`` for a pricer that names none.
    :ivar basis: How the prediction was made, or why there is none.
    :ivar outcome: What the launch's one pricing rule makes of it (:data:`~threetears.evals.run.ArmOutcome`).
    :ivar refusal: The refusal the launch would make of it, word for word; ``None`` unless refused.
    :ivar remedy: What brings it under its cap, or names one; set exactly when ``refusal`` is.
    :ivar call_ceiling_usd: The largest reservation one of its calls will hold against its run's cap, as its kind
        priced it (:class:`~threetears.evals.run.CallCeiling`) — an arm whose largest call is above its cap is
        refused, since its run could never make that call; ``None`` when its kind does not price its calls
        before launch.
    :ivar call_ceiling_lower_bound: Whether ``call_ceiling_usd`` is a floor under the arm's largest call rather than
        its exact ceiling — a subject kind's, priced with its transcripts left out
        (:attr:`~threetears.evals.run.CallCeiling.lower_bound`). Its largest call is reserved at that or more.
    :ivar call_ceiling_estimate: Whether ``call_ceiling_usd`` is built on rates the host's pricer does not guarantee
        (:attr:`~threetears.evals.run.CallCeiling.estimate`): the arm's cap is checked against an estimate. Left out
        of the JSON while false.
    :ivar judging_hold_usd: The most one judge phase asked its run's cap to hold, over the runs the arm is priced from
        (:attr:`~threetears.evals.run.ArmPrice.judging_hold_usd`); ``None`` when none recorded it.
    :ivar finishing_cap_usd: The smallest cap a run that spends its cap figure finishes under
        (:attr:`~threetears.evals.run.ArmVerdict.finishing_cap_usd`). A judged arm's cap must hold, beside that spend,
        the most one trial's judging could be billed, so it is ``predicted_usd`` and ``judging_hold_usd``, to the next
        cent; an arm with no judge needs its cap figure alone. It is never below ``call_ceiling_usd``, under which the
        launch refuses the arm. ``None`` with no prediction, and where no cap would launch the arm. The launch does not
        otherwise hold a cap to it: a smaller one is admitted, and its run may stop before its last trials.
    :ivar host_ceiling_usd: The largest cap a launch may name, the host's own; ``None`` when the host enforces no cap. An
        arm whose ``finishing_cap_usd`` is above it is one no launch can name a finishing cap for.
    :ivar finishing_cap_lower_bound: Whether the arm may need more than ``finishing_cap_usd``, by an amount nothing
        says: it is judged, and no run it is priced from recorded what its judging was held at.
    :ivar served_check_skipped: Each served-model check of the arm's candidate, judge or simulator model that could
        not be made, and why (its provider's model list could not be read now): the launch would go ahead without
        knowing whether the provider still serves that model. A model the list does not name refuses the arm instead.
        Left out of the JSON while empty.
    """

    described: str
    candidate_model: str | None
    case_count: int | None
    case_source: Literal["stored", "generated"]
    n_observations: int | None
    predicted_usd: float | None
    central_usd: float | None
    low_usd: float | None
    method_id: str | None
    basis: str
    outcome: ArmOutcome
    refusal: str | None
    remedy: str | None = None
    band_high_usd: float | None = None
    call_ceiling_usd: float | None = None
    call_ceiling_lower_bound: bool = False
    call_ceiling_estimate: bool = Field(default=False, exclude_if=lambda value: value is False)
    judging_hold_usd: float | None = None
    finishing_cap_usd: float | None = None
    host_ceiling_usd: float | None = None
    finishing_cap_lower_bound: bool = False
    served_check_skipped: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)


class DetectableEffect(EvalBaseModel):
    """The smallest difference one reading would be called better or worse on, or why none can be stated.

    :ivar reading: Whether ``name`` is a measure or a judged dimension.
    :ivar name: The reading.
    :ivar delta: The smallest true difference between two arms, in the reading's unit, that a campaign decided on the
        reading calls with :attr:`DetectableEffects.power`: a yes/no reading by the sign-flip that calls it
        (:func:`~threetears.evals.analysis.separation.shown_gap`), any other by the paired t test, each at
        :attr:`DetectableEffects.per_comparison_alpha`, and the pass rate at its own level
        (:attr:`DetectableEffects.pass_rate`); ``None`` where ``cannot_estimate`` says why.
    :ivar cannot_estimate: Why no difference is stated; ``None`` when one is.
    :ivar basis: ``paired_runs`` when two earlier runs launched differently shared cases, so how far two arms
        disagree about one case was measured; ``unrelated_case_effects`` when no such pair exists and the
        two arms' case levels are taken as unrelated — two independent draws of one arm's between-case
        spread, the most a pairing can leave when arms do not find opposite cases hard. ``None`` with no
        estimate.
    :ivar within_case_sd: The repeat noise around a case's level, pooled over the earlier runs.
    :ivar between_case_sd: The case-to-case spread the paired difference keeps: measured between paired runs
        (``paired_runs``), or one arm's between-case spread (``unrelated_case_effects``, counted twice).
    :ivar difference_sd: The planned standard deviation of one case's difference of means at the planned ``k``.
    :ivar n_history_cases: The earlier cases the between-case figure rests on.
    :ivar run_ids: The earlier runs whose values were read.
    :ivar strict_delta: On the trial pass rate alone (:attr:`DetectableEffects.pass_rate`), the smallest difference
        the stricter test a margin or a floor is read by, its bounded interval, calls with the same power, at the level a
        margin is read at on a first look with none planned and with nothing corrected beside it
        (:func:`~threetears.evals.analysis.separation.reading_detectable_gap`). A floor is read at 95% there, so it calls
        a slightly smaller one. ``None`` where that test calls no difference on so few cases, and on every other reading.
    :ivar rate: Whether the reading is a rate (:func:`~threetears.evals.kernel.metrics.reads_as_rate`).
    :ivar yes_no: Whether it is one whose every earlier trial read yes or no, which the sign-flip calls. A rate that is
        not (a share of an answer's claims) is called only where its bounded interval excludes zero too, and ``delta`` plans
        the t test alone, so its ``delta`` is the least the launch could detect: at it, 20 to 80 planned cases separated
        a rate 37–62% of the time in simulation against the 80% stated (``tests/test_power_preflight.py`` holds the
        20-case row).
    """

    reading: ReadingKind
    name: str
    delta: float | None
    cannot_estimate: str | None
    rate: bool = False
    yes_no: bool = False
    strict_delta: float | None = None
    basis: Literal["paired_runs", "unrelated_case_effects"] | None = None
    within_case_sd: float | None = None
    between_case_sd: float | None = None
    difference_sd: float | None = None
    n_history_cases: int | None = None
    run_ids: list[str] = Field(default_factory=list)


#: What every detectable difference assumes, stated once on the block and rendered with it.
DETECTABLE_EFFECT_ASSUMPTIONS = (
    "the planned arms run the same cases and are compared paired, as a family compares them; one case's difference "
    "of means is near normal (the paired t-test's own assumption — on a coarse 1-5 reading over few "
    "cases it is only approximate); the earlier runs' variance holds for the planned arms; only the one comparison "
    "differs, so Holm's correction asks it to clear α/m (more real differences make each easier to find); the "
    "variance is an estimate from the earlier runs, whose own error is not in the figure; a campaign calls a reading "
    "better or worse only where it is decided on it, so each Δ is for a reading named to decide, at a look that may "
    "spend the whole of α, where the first look of a campaign that plans none may spend half; and a yes/no reading is "
    "planned on the test that calls it, a paired sign-flip, while on any other the test planned is the paired t-test "
    "alone, where a share that is no yes or no is separated only once its bounded interval excludes zero too, which "
    "takes more cases, so such a share's Δ is the least the launch could detect, not what it will"
)

#: Added to :data:`DETECTABLE_EFFECT_ASSUMPTIONS` only where the earlier runs read were not all read under one
#: definition of each host measure, or some recorded none: the variance is pooled over them all the same, so a shift
#: between definitions widens it. Until the planning read keeps them apart, the block says so.
_DEFINITIONS_POOLED = (
    "; and its variance pools earlier runs read under different definitions of a host measure or claim cuts, or under "
    "none recorded"
)


class DetectableEffects(EvalBaseModel):
    """What a launch could detect: per reading, the smallest difference a campaign decided on it would call.

    A power pre-flight beside the price. Each reading's difference is the smallest true difference between two
    arms that the test calling it on cases both arms ran calls with probability :attr:`power`, at the per-comparison
    level the first step of Holm's correction asks of :attr:`family_size` comparisons: the sign-flip on a yes/no reading,
    the paired two-sided t-test on any other's per-case means. **For a share that is no yes or no the t test is the less
    demanding of the two that decide it** (:attr:`DetectableEffect.yes_no`): its bounded interval must also
    exclude zero, whose power has no closed form and is not planned here, so the figure is optimistic for it
    and each such line says so. The variance it plans from is measured,
    never supplied: the within-case (repeat) and between-case components of earlier runs of the same template
    (:func:`~threetears.evals.analysis.stats.variance_components`). With none to measure, it says so.

    :ivar n_cases: The cases per arm the launch plans (the fewest over its arms); ``None`` with no plan.
    :ivar k_runs: The repeats per case the launch plans.
    :ivar family_size: The comparisons the family would correct together: the readings below, times one contrast
        per arm beyond the first (at least one).
    :ivar alpha: The family's level, :data:`~threetears.evals.analysis.stats.SIGNIFICANCE_ALPHA`.
    :ivar per_comparison_alpha: ``alpha / family_size``, the level a lone difference must clear.
    :ivar power: The power each difference is stated at.
    :ivar run_ids: The earlier runs of the template that were read.
    :ivar cannot_estimate: Why nothing could be estimated for any reading; ``None`` when the readings say.
    :ivar effects: One per reading the earlier runs carried.
    :ivar pass_rate: The trial pass rate with every check counted, which decides a campaign that names nothing else: a
        template is read, not a campaign's aspect, so the checks an aspect declares its pass is made of are not known
        here. One row a candidate, at the level a campaign of this one aspect calls each at on its first look with none
        planned (:func:`~threetears.evals.analysis.separation.row_level`), with the stricter test's
        detectable difference beside it (:attr:`DetectableEffect.strict_delta`). A campaign decided on more rows, over
        several aspects, finds less. ``None`` where the earlier runs graded no trial.
    :ivar lead: The pass rate's figure as one plain line, which the block's text leads with; ``None`` with none.
    :ivar assumptions: What every difference here assumes.
    """

    n_cases: int | None
    k_runs: int
    family_size: int
    alpha: float = SIGNIFICANCE_ALPHA
    per_comparison_alpha: float
    power: float = DETECTABLE_POWER
    run_ids: list[str] = Field(default_factory=list)
    cannot_estimate: str | None = None
    effects: list[DetectableEffect] = Field(default_factory=list)
    pass_rate: DetectableEffect | None = None
    lead: str | None = None
    assumptions: str = DETECTABLE_EFFECT_ASSUMPTIONS


class LaunchEstimate(EvalBaseModel):
    """What a launch would cost and whether it would launch, priced by the launch's own rule.

    Built by :func:`~threetears.evals.run.quote_launch` — the launch's argument refusals, its dispatch, each
    arm's plan (``LaunchableKind.plan_arm``) and each arm's price through the host's ``launch_pricer`` — so the
    figure an operator reads here is the figure the launch holds each arm's cap to, and an arm this estimate
    shows refused is an arm the launch refuses, in the same words. It spends nothing.

    :ivar template_id: The template.
    :ivar subject_id: The subject the launch would measure.
    :ivar cassette_mode: The cassette mode, normalised.
    :ivar k_runs: Repeats per case.
    :ivar n_variations: Cases the launch would generate first; ``0`` for stored cases.
    :ivar hypothetical_case_count: The case count each planned arm was priced at in place of its plan's, for a
        hypothetical grid; ``None`` when every arm is priced at its plan, as the launch prices it.
    :ivar cap_usd: The cap each arm's run would be held to; ``None`` when the host enforces none.
    :ivar cap_origin: ``chosen`` when the launch named the cap, ``inherited`` from the host's; ``None`` uncapped.
    :ivar arms: Every arm, in arm order.
    :ivar total_predicted_usd: Every arm's held-to figure, summed — ``None`` when any arm has none, since a total
        missing an arm is not the launch's total.
    :ivar would_launch: Whether no arm would be refused on its price.
    :ivar computed_at: When the estimate was made, the stamp a pivot's prediction carries.
    :ivar detectable_effect: What the launch could detect, per reading (:class:`DetectableEffects`); ``None`` on
        an estimate handed in without one.
    :ivar spend_mode: What the estimated launch spends for, as its arms were planned and priced under it.
    :ivar notices: What planning and pricing the arms told the caller beside the price, in the order told — what the
        template's kind disclosed, then each served-model check that could not be made; the launch says the same in
        its ``notices``.
    """

    template_id: str
    subject_id: str
    cassette_mode: str
    k_runs: int
    n_variations: int
    hypothetical_case_count: int | None
    cap_usd: float | None
    cap_origin: Literal["chosen", "inherited"] | None
    arms: list[ArmEstimate]
    total_predicted_usd: float | None
    would_launch: bool
    computed_at: str
    detectable_effect: DetectableEffects | None = None
    spend_mode: SpendMode = "apparatus"
    notices: list[str] = Field(default_factory=list)

    def planned_costs(self, run_ids: Sequence[str] = ()) -> list[PlannedCost]:
        """Each priced arm as a cost pivot's plan: its model, its template, its observations and its prediction.

        :param run_ids: The runs the launch made, once it has (the run ids its launch job names, as run_ids); empty
            before, when the cost a pivot sets beside each prediction is history the launch did not make.
        :return: One :class:`~threetears.evals.analysis.lenses.cost_estimate.PlannedCost` per arm with a model, a plan
            and a prediction; the prediction's point is the pricer's central estimate where it gave a range (the
            band then running from its lower end to its band's own upper end, never to a cap's safety margin above
            it) and its single figure otherwise.
        """
        planned: list[PlannedCost] = []
        for arm in self.arms:
            if arm.candidate_model is None or arm.n_observations is None or arm.predicted_usd is None:
                continue
            ranged = arm.central_usd is not None
            band_high = arm.band_high_usd if arm.band_high_usd is not None else arm.predicted_usd
            planned.append(
                PlannedCost(
                    model=arm.candidate_model,
                    template_id=self.template_id,
                    run_ids=list(run_ids),
                    n_observations=arm.n_observations,
                    predicted=PredictedValue(
                        value=arm.central_usd if arm.central_usd is not None else arm.predicted_usd,
                        interval_low=arm.low_usd if ranged else None,
                        interval_high=band_high if ranged else None,
                        method_id=arm.method_id or LAUNCH_PRICER_METHOD,
                        computed_at=self.computed_at,
                    ),
                )
            )
        return planned


#: The two shapes a cost pivot's plan arrives in, validated as exactly one.
_PREDICTED_COST: TypeAdapter[CostEstimate | LaunchEstimate] = TypeAdapter(CostEstimate | LaunchEstimate)


#: The method a pivot's prediction names when the host's pricer named none.
LAUNCH_PRICER_METHOD = "launch-pricer"


async def launch_estimate(
    host: OpsHost, arguments: LaunchArguments, scope_id: str, *, n_test_cases: int | None = None
) -> LaunchEstimate:
    """What :func:`~threetears.evals.ops.run_launch` with ``arguments`` would cost, priced by the launch's own rule.

    The launch's own steps, read-only (:func:`~threetears.evals.run.quote_launch`): every refusal it makes before
    pricing is raised as it raises it — a kind's request-level refusals among them — and every arm is planned by
    its kind and priced through the host's ``launch_pricer``, held to the cap the launch would hold it to. So
    the estimate and the launch never price one arm two ways. Nothing is admitted, generated or spent. The
    generation calls a generating launch makes first are priced separately, against the host's out-of-run cap,
    by the launch itself (``EvalStorage.query_out_of_run_spend`` reads what they spent).

    :param host: The launching host.
    :param arguments: What the launch would name.
    :param scope_id: The scope the launch would run in.
    :param n_test_cases: A case count to price each planned arm at in place of its plan's, for a hypothetical grid;
        what the template's kind discloses and refuses where it prices its largest call is asked at it too. ``None``
        prices each at its plan, as the launch would.
    :return: The estimate.
    :raises NotFoundError: The template is not in the scope.
    :raises ValidationFailedError: Any refusal the launch makes before pricing an arm (``monitoring`` stated as its
        ``spend_mode`` among them), or an ``n_test_cases`` below one. The template's earlier runs past the read tier's budget refuse no estimate: the planning block
        says so in its ``cannot_estimate``, and the price is returned (:func:`detectable_effects` called directly
        refuses).
    """
    quote = await quote_launch(
        host.launch,
        template_id=arguments.template_id,
        subject_id=arguments.subject_id,
        models=list(arguments.models),
        k_runs=arguments.k_runs,
        n_variations=arguments.n_variations,
        variation_model=arguments.variation_model,
        overlays=arguments.overlays,
        apparatus_settings=arguments.apparatus_settings,
        max_cost_usd=arguments.max_cost_usd,
        max_metered_calls=arguments.max_metered_calls,
        judge_model=arguments.judge_model,
        simulator_model=arguments.simulator_model,
        scope_id=scope_id,
        case_count=n_test_cases,
        cell_timeout_s=arguments.cell_timeout_s,
        case_set=arguments.case_set,
        spend_mode=arguments.spend_mode,
        measure_latency=arguments.measure_latency,
        arm_schedule=arguments.arm_schedule,
    )
    arms = [_arm_estimate(arm, quote.k_runs, quote.n_variations) for arm in quote.arms]
    predicted = [arm.predicted_usd for arm in arms]
    planned_cases = [arm.case_count for arm in arms if arm.case_count is not None]
    # It reads the template's past runs from the store, so it runs off the loop.
    detectable = await run_blocking(
        host.eval_host.blocking_executor,
        partial(
            _planning_block,
            host.eval_host,
            scope_id,
            quote.template_id,
            n_cases=min(planned_cases) if planned_cases else None,
            k_runs=quote.k_runs,
            n_arms=len(arms),
        ),
    )
    return LaunchEstimate(
        template_id=quote.template_id,
        subject_id=quote.subject_id,
        cassette_mode=quote.cassette_mode,
        k_runs=quote.k_runs,
        n_variations=quote.n_variations,
        hypothetical_case_count=quote.case_count,
        cap_usd=quote.arms[0].cap_usd,
        cap_origin=quote.arms[0].cap_origin,
        arms=arms,
        total_predicted_usd=None if None in predicted else math.fsum(p for p in predicted if p is not None),
        would_launch=all(arm.outcome != "refused" for arm in arms),
        computed_at=datetime.now(UTC).isoformat(),
        detectable_effect=detectable,
        spend_mode=quote.spend_mode,
        notices=list(quote.notices),
    )


def _planning_block(
    host: EvalHost, scope_id: str, template_id: str, *, n_cases: int | None, k_runs: int, n_arms: int
) -> DetectableEffects:
    """A launch estimate's planning block: :func:`detectable_effects`, or, when the template's earlier runs are past
    the read tier's budget, the block saying so in ``cannot_estimate``.

    The price does not depend on the block, so a planning read past the budget blocks only the block: it is a
    disclosure on the estimate, never a refusal of it. :func:`detectable_effects` refuses runs past the budget by
    their matrices before reading any result, and a read that returned more results than the budget once its walk is
    done; either refusal is logged at WARNING. Every other refusal propagates.
    """
    try:
        return detectable_effects(host, scope_id, template_id, n_cases=n_cases, k_runs=k_runs, n_arms=n_arms)
    except ValidationFailedError as refused:
        if "result_budget" not in refused.details:
            raise
        details = refused.details
        held = (
            f"hold about {details['results_estimated']} results by their matrices"
            if "results_returned" not in details
            else f"returned {details['results_returned']} results"
        )
        # No reading reaches the block (none was read, or the read was refused once walked), so the family is the one
        # contrast per arm a launch of these arms would test.
        family_size = max(1, n_arms - 1)
        return DetectableEffects(
            n_cases=n_cases,
            k_runs=k_runs,
            family_size=family_size,
            per_comparison_alpha=SIGNIFICANCE_ALPHA / family_size,
            cannot_estimate=(
                f"the earlier runs of template {template_id!r} {held}, past the read tier's budget of "
                f"{details['result_budget']}, so their variances were not read; {refused.remedy}"
            ),
        )


#: The operation a launch's planning read past the read budget is refused as.
_PLANNING_LENS = "detectable_effects"

#: How a launch's planning read past the read budget narrows: the refusal's remedy begins with it.
_NARROW_THE_PLANNING_READ = (
    "archive the template's earlier runs the plan need not read (it leaves archived runs out), or estimate a launch "
    "of a template with fewer earlier runs"
)


def detectable_effects(
    host: EvalHost, scope_id: str, template_id: str, *, n_cases: int | None, k_runs: int, n_arms: int
) -> DetectableEffects:
    """What a launch of ``template_id`` with ``n_cases`` cases and ``k_runs`` repeats could detect, per reading.

    Reads every earlier run of the template in the scope (archived runs left out, as every quality view
    leaves them) and each reading a comparison family would test on it
    (:func:`~threetears.evals.analysis.bundle.comparisons.planning_readings`). Per reading, the within-case and
    between-case variance of those runs (:func:`~threetears.evals.analysis.stats.variance_components`) give one case's
    planned difference of means its spread: ``between + 2·within/k``, where ``between`` is how far two arms disagree
    about one case — measured over two earlier runs launched differently on shared cases where there are any
    (:func:`~threetears.evals.analysis.stats.paired_case_variance`), and otherwise twice one arm's
    between-case variance, the two arms' case levels taken as unrelated. The smallest difference called
    at :data:`~threetears.evals.analysis.stats.DETECTABLE_POWER` at ``α/m`` follows, on a yes/no reading by the test that
    calls it (:func:`~threetears.evals.analysis.separation.shown_gap`) and on any other by the paired t test
    (:func:`~threetears.evals.analysis.stats.paired_detectable_difference`). No variance is ever supplied: with
    no earlier run, or too few repeated cases, the reading says it cannot estimate and why.

    :param host: The host whose store holds the earlier runs and whose vocabulary reads them.
    :param scope_id: The scope.
    :param template_id: The template the launch runs.
    :param n_cases: The cases per arm the launch plans; ``None`` when its kind plans none.
    :param k_runs: The repeats per case.
    :param n_arms: The arms the launch runs.
    :return: The block.
    :raises ValidationFailedError: The template's earlier runs are estimated past
        :data:`~threetears.evals.analysis.reads.PLANNING_READ_BUDGET` results by their matrices (refused before any result
        is read), or their read returned more than it (refused once the read is walked). A launch estimate reports
        that in the block's ``cannot_estimate`` instead, and is still priced (:func:`launch_estimate`).
    """
    runs = [run for run in list_runs(host, scope_id) if run.template_id == template_id]
    # Every result of every earlier run is read, so the read is held to the read tier's budget as the aggregates are:
    # estimated off the listing above before any result is read, then counted as the read is walked.
    hold_to_read_budget(
        _PLANNING_LENS, scope_id, runs, budget=read_tier.PLANNING_READ_BUDGET, how=_NARROW_THE_PLANNING_READ
    )
    # One read of every earlier run's results, as their compact readings, walked once a page at a time in the store's
    # own order across the runs (``in_store_order``), each reading read down to its values before the next page
    # (:func:`planning_readings`, which groups by run itself, so the order across runs reaches no answer): a template's
    # history read whole held every result of every run at once. The read holds one page of results and their readings
    # at a time, on either path; on the engine's path its key read is one call for every run.
    read_counts: dict[str, int] = {}
    holding: dict[str, list[ResultView]] = {}
    passes: dict[str, dict[str, list[float]]] = {}
    with host.storage.iter_result_readings([run.id for run in runs], scope_id, in_store_order=True) as read:
        counted = _counted(read, read_counts, holding)
        readings = planning_readings(runs, _passing(counted, passes, host.profile), profile=host.profile)
    hold_to_read_budget(
        _PLANNING_LENS,
        scope_id,
        runs,
        budget=read_tier.PLANNING_READ_BUDGET,
        how=_NARROW_THE_PLANNING_READ,
        returned=sum(read_counts.values()),
    )
    runs = [run for run in runs if run.id in read_counts]
    family_size = max(1, len(readings)) * max(1, n_arms - 1)
    block = DetectableEffects(
        n_cases=n_cases,
        k_runs=k_runs,
        family_size=family_size,
        per_comparison_alpha=SIGNIFICANCE_ALPHA / family_size,
        run_ids=[run.id for run in runs],
        # Read as the cells read the runs (one result holding a host measure says what all of a run's would).
        assumptions=DETECTABLE_EFFECT_ASSUMPTIONS
        + (_DEFINITIONS_POOLED if measure_definition_levels(runs, holding) else ""),
    )
    if not runs:
        return block.model_copy(
            update={
                "cannot_estimate": (
                    f"no earlier run of template {template_id!r} with results is in scope {scope_id!r}, so no "
                    "variance is measured to plan from"
                )
            }
        )
    if n_cases is None:
        return block.model_copy(update={"cannot_estimate": "the launch plans no case count to plan a test over"})
    if n_cases < 2:
        return block.model_copy(
            update={"cannot_estimate": f"a paired test needs two cases per arm; the launch plans {n_cases}"}
        )
    if not readings:
        return block.model_copy(
            update={"cannot_estimate": "the earlier runs carry no reading a comparison family would test"}
        )
    # The host's settings alone: a replicate is a second set-up of one arm, and moves no effect a test could detect.
    launched = {
        run.id: (run.candidate_model, run.overlays, first_setup_settings(run.apparatus_settings)) for run in runs
    }
    effects = [
        _detectable_effect(
            reading,
            launched,
            n_cases=n_cases,
            k_runs=k_runs,
            alpha=block.per_comparison_alpha,
            rate=_planned_as_rate(reading, host),
        )
        for reading in readings
    ]
    rows = max(1, n_arms - 1)
    pass_rate = _pass_rate_effect(passes, launched, n_cases=n_cases, k_runs=k_runs, rows=rows)
    return block.model_copy(
        update={
            "effects": effects,
            "pass_rate": pass_rate,
            "lead": None
            if pass_rate is None
            else _pass_rate_lead(pass_rate, n_cases=n_cases, k_runs=k_runs, rows=rows),
        }
    )


def _passing(
    readings: Iterable[ResultView], passes: dict[str, dict[str, list[float]]], profile: HostProfile
) -> Iterator[ResultView]:
    """``readings``, each handed on as it is read, its trial's end kept in ``passes`` per run and case: 1 where it
    passed and 0 where it failed, as the scoreboard reads a trial
    (:func:`~threetears.evals.analysis.bundle.trials.read_trial`, at the host's pass threshold with no behavior
    named); a lost trial is in no case's share. A run none of whose trials carried a pass criterion is kept out by
    :func:`_pass_rate_effect`, which reads only runs that failed or graded something.

    :param readings: The read's readings, walked once.
    :param passes: Where each run's trials are kept, by run id then case id; ``"__graded__"`` is no case, and holds a
        value once a trial of the run carried a criterion.
    :param profile: The host whose checks and threshold a trial is read by.
    :return: The readings, in their order.
    """
    threshold = profile.bars.pass_threshold(None)
    for reading in readings:
        catalog = measure_catalog_of([reading], profile.measures)
        trial = read_trial(reading, PassStandard(threshold=threshold, catalog=catalog))
        if trial.state != "lost":
            run = passes.setdefault(reading.eval_run_id, {})
            run.setdefault(reading.test_case_id, []).append(1.0 if trial.state == "passed" else 0.0)
            if not trial.no_criterion:
                run.setdefault(_GRADED, []).append(1.0)
        yield reading


#: The key under which :func:`_passing` records that a run graded a trial: no case id is spelled so.
_GRADED = "__graded__"


def _pass_rate_effect(
    passes: Mapping[str, Mapping[str, list[float]]],
    launched: Mapping[str, object],
    *,
    n_cases: int,
    k_runs: int,
    rows: int,
) -> DetectableEffect | None:
    """The trial pass rate's detectable difference, as a campaign decided on its ``rows`` comparisons alone calls one at
    its first look with none planned, and beside it the stricter test's, which reads a margin or a floor. None where no
    earlier run graded a trial."""
    graded = {
        run_id: {case: values for case, values in by_case.items() if case != _GRADED}
        for run_id, by_case in passes.items()
        if _GRADED in by_case
    }
    if not graded:
        return None
    reading = PlanningReading("measure", TRIAL_PASS_NAME, True, (0.0, 1.0), graded)
    alpha = 1.0 - row_level(read_share(None, 1), rows)
    effect = _detectable_effect(reading, launched, n_cases=n_cases, k_runs=k_runs, alpha=alpha, rate=True)
    if effect.difference_sd is None or effect.difference_sd <= 0.0:
        return effect
    level = looks_confidence(INTERVAL_LEVEL, look_parts(None, 1))
    strict = reading_detectable_gap(100.0 * effect.difference_sd, n_cases, level, power=DETECTABLE_POWER)
    return effect.model_copy(update={"strict_delta": None if strict is None else strict / 100.0})


def _pass_rate_lead(effect: DetectableEffect, *, n_cases: int, k_runs: int, rows: int) -> str | None:
    """The pass rate's detectable difference as the one plain line an estimate leads with; None with no figure.

    It names what it is the reach of, since every further row a campaign is decided on takes a larger gap, and the
    stricter test's reach beside it, since a claim against a margin or a floor is that test's. That test's
    level is not shared among the versions, so with several of them its reach can be the smaller, and it is then left out, as
    it is where the two print alike: a launch sized for the gap named is sized for it too."""
    if effect.delta is None:
        return None
    forms = PageForms.off_page()
    gap = forms.whole_points(100 * effect.delta).digits
    tries = "one try each" if k_runs == 1 else f"{k_runs} tries each"
    arms = "one new version" if rows == 1 else f"each of {forms.count_alone(rows).text} new versions"
    line = (
        f"{n_cases} cases, {tries}: a gap of about {gap} points in the pass rate, every check counted, would be called "
        f"better or worse about 4 times in 5, and smaller ones could be missed. That is at the first look where no number of "
        f"looks is declared, in a campaign decided on the pass rate of {arms} alone; anything else it is decided on "
        "makes the gap it needs larger"
    )
    if effect.strict_delta is None:
        return f"{line}. The stricter test a margin or a floor is read by cannot call a gap of any size on so few cases"
    strict = forms.whole_points(100 * effect.strict_delta).digits
    if effect.strict_delta <= effect.delta or strict == gap:
        return line
    return (
        f"{line}. The stricter test a margin or a floor is read by would call a gap of about {strict} points about 4 times "
        "in 5"
    )


def _planned_as_rate(reading: PlanningReading, host: EvalHost) -> bool:
    """Whether a family would read ``reading`` as a rate, and so separate it only on its bounded interval too."""
    if reading.reading == "measure":
        descriptor = describe_reported_measure(reading.name, host.profile.measures)
        return reads_as_rate("measure", reading.name, descriptor=descriptor)
    return reads_as_rate(reading.reading, reading.name, value_range=reading.value_range)


def _counted(
    readings: Iterable[ResultView], counts: dict[str, int], holding: dict[str, list[ResultView]]
) -> Iterator[ResultView]:
    """``readings``, each handed on as it is read, counted per run into ``counts``: which runs the planning read found
    results of, and how many, known once the walk ends; and kept in ``holding``, per run, the first that holds a host
    measure, each counted under a claim cut none kept before it holds (or holding a claim tally whose cut was never
    recorded, where none kept before it does), and each holding a claim criterion under a definition none kept before
    it holds, tallied or lost apart, all :func:`~threetears.evals.analysis.bundle.observations.measure_definition_levels`
    asks of them. A lost cell's definition is read beside its siblings' (:func:`claim_definitions` reads it as a
    tallied sibling under the same definition does), so read alone it never stands in for a tallied one: the kept
    results then read as the whole run does.

    :param readings: The read's readings, walked once.
    :param counts: Where each run's count is added.
    :param holding: Where each run's kept results are, by run id.
    :return: The readings, in their order.
    """
    cut: dict[str, set[str | None]] = {}
    graded: dict[str, set[tuple[str, str | None, bool]]] = {}
    measured: set[str] = set()
    for reading in readings:
        run_id = reading.eval_run_id
        counts[run_id] = counts.get(run_id, 0) + 1
        held = cut.setdefault(run_id, set())
        defined = graded.setdefault(run_id, set())
        # The cut its cells were counted under, as claim_cuts reads it: one per result; and each claim criterion's
        # definition, as claim_definitions reads it of this result alone, kept apart by whether it holds a tally, since
        # a lost cell's definition is settled only beside its siblings'.
        cuts = claim_cuts([reading])
        claims = {
            (name, f, name in reading.claim_tallies)
            for name, held_f in claim_definitions([reading]).items()
            for f in held_f
        }
        measures = run_id not in measured and holds_host_measure(reading.host_measures)
        if measures or not cuts <= held or not claims <= defined:
            holding.setdefault(run_id, []).append(reading)
            held |= cuts
            defined |= claims
            if measures:
                measured.add(run_id)
        yield reading


def _detectable_effect(
    reading: PlanningReading, launched: Mapping[str, object], *, n_cases: int, k_runs: int, alpha: float, rate: bool
) -> DetectableEffect:
    """One reading's detectable difference (see :func:`detectable_effects`)."""
    run_ids = sorted(reading.repeats)
    yes_no = rate and all(
        value in (0.0, 1.0) for by_case in reading.repeats.values() for values in by_case.values() for value in values
    )
    unestimated = DetectableEffect(
        reading=reading.reading, name=reading.name, delta=None, cannot_estimate=None, rate=rate, yes_no=yes_no
    )
    components = variance_components([list(by_case.values()) for by_case in reading.repeats.values()])
    if components is None:
        return unestimated.model_copy(
            update={
                "run_ids": run_ids,
                "cannot_estimate": (
                    "fewer than two earlier cases were repeated (k of 2 or more) on one run, so repeat noise cannot "
                    "be told from case-to-case spread"
                ),
            }
        )
    pairs = []
    for index, left in enumerate(run_ids):
        for right in run_ids[index + 1 :]:
            if launched[left] == launched[right]:
                continue
            shared = sorted(set(reading.repeats[left]) & set(reading.repeats[right]))
            pairs.append(
                ([reading.repeats[left][case] for case in shared], [reading.repeats[right][case] for case in shared])
            )
    paired = paired_case_variance(pairs, components.within_case)
    between, n_history, basis = (
        (paired[0], paired[1], "paired_runs")
        if paired is not None
        else (2.0 * components.between_case, components.n_cases, "unrelated_case_effects")
    )
    difference_sd = math.sqrt(between + 2.0 * components.within_case / k_runs)
    measured = unestimated.model_copy(
        update={
            "basis": basis,
            "within_case_sd": math.sqrt(components.within_case),
            "between_case_sd": math.sqrt(between),
            "difference_sd": difference_sd,
            "n_history_cases": n_history,
            "run_ids": run_ids,
        }
    )
    if difference_sd == 0.0:
        return measured.model_copy(
            update={
                "cannot_estimate": (
                    "the earlier runs show no spread on this reading, case to case or repeat to repeat, so no test's "
                    "power can be planned from them"
                )
            }
        )
    if yes_no:
        gap = shown_gap(100.0 * difference_sd, n_cases, 1.0 - alpha, power=DETECTABLE_POWER)
        if gap is None:
            return measured.model_copy(
                update={
                    "cannot_estimate": (
                        f"on {n_cases} cases no difference, however large, would be called this often at the level a "
                        "campaign reads it at"
                    )
                }
            )
        return measured.model_copy(update={"delta": gap / 100.0})
    delta = paired_detectable_difference(n_cases, difference_sd, alpha=alpha)
    forms = PageForms.off_page()
    if reading.value_range is not None and delta > reading.value_range[1] - reading.value_range[0]:
        return measured.model_copy(
            update={
                "cannot_estimate": (
                    f"the difference it would take ({forms.lone(delta, measure=reading.name, kind=reading.reading).text}) is wider than the reading's range "
                    "allows, "
                    "so no difference is found with this power at this size"
                )
            }
        )
    return measured.model_copy(update={"delta": delta})


def _arm_estimate(arm: ArmVerdict, k_runs: int, n_variations: int) -> ArmEstimate:
    """One arm's verdict, as the estimate reports it.

    :param arm: The verdict.
    :param k_runs: Repeats per case.
    :param n_variations: Cases the launch generates; ``0`` for stored cases.
    :return: The arm.
    """
    plan = arm.plan
    price = arm.price
    held = price.judging_hold_usd if arm.judged else None
    return ArmEstimate(
        described=arm.described,
        candidate_model=arm.candidate_model,
        case_count=plan.case_count if plan is not None else None,
        case_source="generated" if n_variations > 0 else "stored",
        n_observations=plan.case_count * k_runs if plan is not None else None,
        predicted_usd=price.predicted_usd,
        central_usd=price.central_usd,
        low_usd=price.low_usd,
        band_high_usd=price.band_high_usd,
        method_id=price.method_id,
        basis=price.basis,
        outcome=arm.outcome,
        refusal=arm.refusal,
        remedy=arm.remedy,
        call_ceiling_usd=plan.call_ceiling.usd if plan is not None and plan.call_ceiling is not None else None,
        call_ceiling_lower_bound=plan is not None and plan.call_ceiling is not None and plan.call_ceiling.lower_bound,
        call_ceiling_estimate=plan is not None and plan.call_ceiling is not None and plan.call_ceiling.estimate,
        judging_hold_usd=held,
        finishing_cap_usd=arm.finishing_cap_usd,
        host_ceiling_usd=arm.host_ceiling_usd,
        finishing_cap_lower_bound=arm.finishing_cap_usd is not None and arm.judged and held is None,
        served_check_skipped=[
            notice for check in (plan.served_checks if plan is not None else ()) if (notice := check.skipped_notice())
        ],
    )


def _band_from_history(forms: PageForms, low: float, centre: float, high: float) -> str:
    """A band as the history computed it, for a basis whose cap reads a margin above it: its ends, and how far each
    sits from the centre, so a reader can judge whether one or two percent matters.

    :param forms: The surface's forms.
    :param low: The band's lower end.
    :param centre: The central estimate.
    :param high: The band's upper end.
    :return: The words, after "the band from history".
    """
    if low == high:
        return f"has no width, at {forms.money_limit(centre).text}"

    def share(gap: float) -> str:
        return f"{forms.lone(100 * gap / centre).text}%"

    return (
        f"is {forms.money_limit(low).text}-{forms.money_limit(high).text} ({share(centre - low)} below to "
        f"{share(high - centre)} above {forms.money_limit(centre).text})"
    )


def history_launch_pricer(host: EvalHost) -> LaunchPricer:
    """The engine's launch pricer: an arm bounded from the scope's usage history of runs launched as it will be.

    What a :class:`~threetears.evals.run.LaunchHost` takes as ``launch_pricer`` to price every arm of a launch
    before any launcher runs — an arm over the template's stored cases and one whose cases its launch generates
    alike, priced by this one rule and counted by its source (``derived`` from the template's stored cases, or
    ``generated``). **The history is the runs launched the way the arm will be**: the same template on the
    same candidate model at the same cassette mode, scored by the same judges (the model each scored dim was
    requested from, ``EvalRun.effective_judges``, against the arm's planned judges — so a dim whose config names
    its own model, and a role default that has moved since, are both matched by the model that actually scored),
    driven by the same simulator (the resolved ``EvalRun.simulator_model``) and with the same resolved apparatus
    settings, archived runs included. A run judged by another model, or with its rig set up otherwise, spent
    differently, and pricing an arm from it would bias the prediction by whatever the difference costs — low,
    when the arm's judge is the dearer one, and the generation paid before the run's own cap could say so. What
    it does not match: a judge config's prompt — two configs on one model are one judge here, a prompt moving a
    judgement's cost far less than a model does. Only the matching runs' results are read, one run at a time,
    rather than every result in the scope for every arm.

    Each arm is priced from those results' per-observation costs scaled to the arm's planned cases and repeats,
    and **its prediction is the band's upper end**, since the launch holds that figure to the arm's cap
    (:class:`~threetears.evals.run.ArmPrice`): a central estimate admits an arm that then runs past its cap
    about as often as the run lands above the centre. The central estimate and the lower end ride along beside
    it. **The prediction is never less than the central estimate plus the cost estimate's safety margin**
    (``COST_BAND_SAFETY_MARGIN``) of it: a history with no spread, or almost none, bands an arm at its estimate,
    which would cap it there. Where that floor stands above the band's upper end, the prediction is the floor, the
    band's own upper end rides along as :attr:`~threetears.evals.run.ArmPrice.band_high_usd`, and the basis states
    both: the band from history, with how far each end sits from the estimate, and the cap the margin sets, with how
    far it stands above the band's end. A history too thin to band (fewer than
    :data:`~threetears.evals.analysis.COST_ESTIMATE_MIN_BASIS` priced past results) bounds nothing, and predicts
    nothing, as does a scope with no priced history of the condition — the launch reads both as unknown.

    **A template's new revision prices from the revision before it** while it has no priced result of its own. A
    revision a reset writes (:func:`~threetears.evals.run.reset_definitions`) is a new record, so its own history
    starts empty; the pricer then walks back through the name's earlier revisions (each one revision below the
    last), drawing on the first whose runs launched as the arm will be hold priced results, and the basis says so:
    ``priced from revision 1 of '<name>': this revision has no priced result yet; model, judge, simulator and
    apparatus unchanged (...)``. It crosses a step only where the template leaves what a run spends alone (its
    candidate kind, judged dimensions with their judge pins, conversation shape, world seed and allowed tools); a
    step changing any of them stops the walk, and the arm reads unpriced naming what changed. An earlier revision priced
    only under other launch conditions is named with the conditions that differ. A revision with priced results of its
    own is priced from them alone. This is pricing only: analysis never pools two revisions' results.

    **A template with no priced history, its own or its revisions', borrows from its siblings'.** A sibling is another
    template in the scope, of the same candidate kind and not a revision of the arm's own. Only its runs launched as
    the arm will be are drawn on (the same candidate model, cassette mode, judges, simulator, apparatus and overlays),
    and only on the arm's subject. A sibling whose template differs from the arm's in what a run spends (its judged
    dimensions with their judge pins, conversation shape, world seed, allowed tools or kind spec) is not drawn on, and
    is named: the estimate is per case, and a case's cost cannot be scaled across such a change. The price says it is
    borrowed: its method is ``borrowed-history`` and its basis names each sibling and its result count. Its band is
    never narrower than a direct estimate's from the same results, nor than the cap's safety margin either side of
    its centre (:func:`~threetears.evals.analysis.lenses.cost_estimate.compute_borrowed_cost`), and needs results
    over at least :data:`~threetears.evals.analysis.COST_ESTIMATE_MIN_BASIS` cases. A borrowed figure budgets a
    launch only; it never enters a reading, a cell, a pool or a recommendation. With no sibling to draw on, the arm
    reads unpriced, and its basis says what its own history and its siblings lack, naming the sibling whose priced run
    comes closest to the arm's launch and what that run differs in.

    :param host: The host whose store holds the history and whose vocabulary reads it.
    :return: The pricer.
    """

    def priced_history(
        quote: ArmQuote, template_id: str, scope_runs: Sequence[EvalRun]
    ) -> tuple[CostEstimateCell, list[EvalRun]]:
        """What the priced results of the runs of ``template_id`` launched as the arm will be predict for it, and those
        runs, among ``scope_runs`` (the scope's runs, archived ones included, listed once for the arm)."""
        runs = [run for run in scope_runs if run.template_id == template_id and not _launch_differences(run, quote)]
        # Each run read a page at a time, and of each of the arm's model's results only what the estimate reads: a
        # template's history is every result of every run of it, which no launch, nor a take-up's replay, holds whole.
        observations = [
            CostObservation.of(result)
            for run in runs
            for result in iter_run_results(host.storage, run, page_results=RUN_RESULTS_PAGE)
            if result.model == quote.candidate_model
        ]
        estimate = compute_estimate_cost(
            runs,
            observations,
            models=[quote.candidate_model],
            k_runs=quote.k_runs,
            n_test_cases=quote.case_count,
            n_test_cases_source="generated" if quote.case_source == "generated" else "derived",
            cassette_mode=quote.cassette_mode,
            template_id=template_id,
            profile=host.profile,
        )
        [cell] = estimate.cells
        return cell, runs

    def priced(
        cell: CostEstimateCell,
        predicted: PredictedValue,
        condition: str,
        runs: Sequence[EvalRun],
        drawn_on: str = "",
    ) -> ArmPrice:
        """The arm's price from a cell holding priced results (``predicted``, its prediction) of ``runs``, or why they
        bound nothing."""
        forms = PageForms.off_page()
        if predicted.interval_high is None:
            return ArmPrice(
                predicted_usd=None,
                basis=(
                    f"{drawn_on}{cell.n_historical} priced past result(s) of {condition} are too few to bound the arm "
                    f"(a band needs {COST_ESTIMATE_MIN_BASIS}; their mean alone puts it at "
                    f"{forms.money_limit(predicted.value).text})"
                ),
            )
        low, centre, high = predicted.interval_low or 0.0, predicted.value, predicted.interval_high
        floor = centre * (1 + COST_BAND_SAFETY_MARGIN)
        if floor > high:
            held = (
                f"the band from history {_band_from_history(forms, low, centre, high)}; the cap reads "
                f"{forms.money_limit(floor).text}, the {forms.share(COST_BAND_SAFETY_MARGIN).text} safety "
                "margin above the "
                f"estimate, wider than the band by {forms.money_limit(floor - high).text}"
            )
        else:
            held = (
                f"the upper end of the band {forms.money_limit(low).text}-{forms.money_limit(high).text} "
                "around "
                f"{forms.money_limit(centre).text}"
            )
        return ArmPrice(
            predicted_usd=max(high, floor),
            central_usd=centre,
            low_usd=predicted.interval_low,
            band_high_usd=high,
            method_id=predicted.method_id,
            basis=(
                f"{drawn_on}{held}, method {predicted.method_id}, from {cell.n_historical} priced past result(s) of "
                f"{condition}" + (f" ({cell.band_basis})" if cell.band_basis else "")
            ),
            judging_hold_usd=_largest_judging_hold(runs),
        )

    def borrowed(
        quote: ArmQuote, template: EvalTemplate, launched: str, scope_runs: Sequence[EvalRun]
    ) -> ArmPrice | str:
        """The arm's price borrowed from its sibling templates' priced results, or why none prices it.

        A sibling is another template in the scope (not a revision of the arm's own) of the same candidate kind, and
        it is drawn on only through its runs launched as the arm will be, on the arm's subject, and only while its
        template leaves what a run spends as the arm's does (:func:`_pricing_shape`): the estimate is per case, and
        a case's cost cannot be scaled across a change there.

        **What it reads is bounded by its answer, not by how many siblings, and runs of them, the scope holds.** The
        siblings are read in one batch. Only a matching run's results are read whole, since they are what the price is
        drawn from. Only where nothing prices the arm does the reason name the one sibling holding the closest priced
        run among all their runs not launched as the arm will be (:func:`_closest_priced`): each run's differences come
        from its own document, and which runs hold a priced result is asked a bounded batch at a time, closest first,
        stopping at the first batch that holds one. An arm a sibling prices asks nothing of the runs that do not match.
        """
        runs_by_template: dict[str, list[EvalRun]] = {}
        for run in scope_runs:
            if run.template_id is not None and run.template_id != template.id:
                runs_by_template.setdefault(run.template_id, []).append(run)
        loaded = {stored.id: stored for stored in host.storage.load_templates(sorted(runs_by_template), quote.scope_id)}
        # Each sibling, its runs launched otherwise than the arm will be, and those launched as it will.
        siblings: list[tuple[EvalTemplate, list[EvalRun], list[EvalRun]]] = []
        for sibling_id in sorted(runs_by_template):
            sibling = loaded.get(sibling_id)
            if sibling is None or sibling.name == template.name or sibling.candidate_kind != template.candidate_kind:
                continue
            unmatched: list[EvalRun] = []
            matching: list[EvalRun] = []
            for run in runs_by_template[sibling_id]:
                (unmatched if _sibling_differences(run, quote) else matching).append(run)
            siblings.append((sibling, unmatched, matching))
        # Each reason keyed by its sibling's place, so the closest priced run's, found only when nothing prices the
        # arm, reads where that sibling stands among the rest.
        reasons: list[tuple[int, str]] = []
        observations: list[CostObservation] = []
        drawn_on: list[str] = []
        drawn_from: list[EvalRun] = []
        for place, (sibling, _unmatched, matching) in enumerate(siblings):
            named = f"template {sibling.name!r} ({sibling.id!r})"
            if not matching:
                continue
            if changed := _sibling_shape_changes(sibling, template):
                reasons.append(
                    (
                        place,
                        f"{named} differs from the arm's in {', '.join(changed)}, across which a case's cost cannot "
                        "be scaled",
                    )
                )
                continue
            # Read a page at a time, and of the arm's model only, as the arm's own history is.
            its_own = [
                CostObservation.of(result)
                for run in matching
                for result in iter_run_results(host.storage, run, page_results=RUN_RESULTS_PAGE)
                if result.model == quote.candidate_model
            ]
            n_priced = sum(1 for observation in its_own if observation.cost_usd is not None)
            if n_priced:
                observations += its_own
                drawn_from += matching
                drawn_on.append(f"{named}, {n_priced} result(s)")
        borrowing: BorrowedCost | None = compute_borrowed_cost(
            observations, n_cases=quote.case_count, k_runs=quote.k_runs
        )
        if borrowing is None:
            # Only an arm nothing prices names the closest priced run, so only it asks which unmatched runs are priced.
            # No sibling's matching run priced it, so every sibling is a candidate, one with a matching run included.
            closest = _closest_priced(
                host,
                quote.scope_id,
                [run for _sibling, unmatched, _matching in siblings for run in unmatched],
                lambda run: _sibling_differences(run, quote),
            )
            if closest is not None:
                [(place, sibling)] = [
                    (place, sibling)
                    for place, (sibling, _unmatched, _matching) in enumerate(siblings)
                    if sibling.id == closest[0].template_id
                ]
                reasons.append(
                    (
                        place,
                        f"template {sibling.name!r} ({sibling.id!r})'s priced runs differ in {', '.join(closest[1])}",
                    )
                )
            missing = (
                f"nor has any other template of kind {template.candidate_kind!r} a priced result on subject "
                f"{quote.subject_id!r} {launched}"
            )
            return "; ".join([missing, *(reason for _place, reason in sorted(reasons))])
        forms = PageForms.off_page()
        predicted = borrowing.predicted
        sources = "; ".join(drawn_on)
        if predicted.interval_high is None:
            return (
                f"the {borrowing.n_historical} priced result(s) of sibling templates ({sources}) cover "
                f"{borrowing.n_cases} case(s), too few to bound an arm whose cases are new (a borrowed band needs "
                f"{COST_ESTIMATE_MIN_BASIS} cases and {COST_ESTIMATE_MIN_BASIS} results; their mean alone puts it at "
                f"{forms.money_limit(predicted.value).text})"
            )
        cell = CostEstimateCell(
            model=quote.candidate_model,
            n_observations=quote.case_count * quote.k_runs,
            n_historical=borrowing.n_historical,
            mean_cost_per_observation=borrowing.mean_cost_per_observation,
            predicted=predicted,
            basis="historical",
            band_basis=borrowing.band_basis,
            n_unpriced_historical=borrowing.n_unpriced_historical,
        )
        return priced(
            cell,
            predicted,
            f"sibling templates on subject {quote.subject_id!r} {launched}",
            drawn_from,
            drawn_on=f"borrowed from {sources}: template {template.name!r} has no priced result of its own; the "
            f"same candidate kind, subject, overlays, kind spec, {_PRICING_UNCHANGED}; a budgeting figure only, never "
            "a reading; ",
        )

    def mismatched(quote: ArmQuote, walked: Sequence[EvalTemplate], scope_runs: Sequence[EvalRun]) -> list[str]:
        """What the closest priced run of each earlier revision in ``walked`` was launched under otherwise than the arm
        will be; nothing said of a revision holding none."""
        said: list[str] = []
        for earlier in walked:
            runs = [run for run in scope_runs if run.template_id == earlier.id]
            closest = _closest_priced(host, quote.scope_id, runs, lambda run: _launch_differences(run, quote))
            if closest is not None and closest[1]:
                said.append(f"revision {earlier.revision}'s priced runs differ in {', '.join(closest[1])}")
        return said

    def or_borrowed(
        quote: ArmQuote,
        template: EvalTemplate | None,
        launched: str,
        basis: str,
        scope_runs: Sequence[EvalRun],
        walked: Sequence[EvalTemplate] = (),
    ) -> ArmPrice:
        """The arm's price borrowed from its siblings when its own history and its revisions price nothing
        (``basis`` says why they do not); unpriced, saying what each lacks, when no sibling prices it either.
        ``walked`` is each earlier revision read for a price that gave none: how its priced runs differ is found, as
        the siblings' closest is, only for an arm nothing prices."""
        if template is None:
            return ArmPrice(predicted_usd=None, basis=basis)
        sibling = borrowed(quote, template, launched, scope_runs)
        if isinstance(sibling, ArmPrice):
            return sibling
        return ArmPrice(predicted_usd=None, basis="; ".join([basis, *mismatched(quote, walked, scope_runs), sibling]))

    def price(quote: ArmQuote) -> ArmPrice:
        judges = dict(quote.judge.effective_judges) if quote.judge is not None else None
        launched = (
            f"on {quote.candidate_model!r} at cassette mode {quote.cassette_mode!r}, judged by {judges!r}, simulator "
            f"{quote.simulator_model!r} and apparatus settings {dict(quote.apparatus_settings)!r}"
        )
        condition = f"template {quote.template_id!r} {launched}"
        # Listed once for the arm: every step below reads its runs from this one listing (its own history, each earlier
        # revision's, its siblings'), so no step's read of the scope grows with how many steps the arm takes.
        scope_runs = list_runs(host, quote.scope_id, include_archived=True)
        cell, runs = priced_history(quote, quote.template_id, scope_runs)
        if cell.predicted is not None:
            return priced(cell, cell.predicted, condition, runs)
        unpriced = (
            f"; {cell.n_unpriced_historical} past result(s) ran unpriced and cannot be drawn on"
            if cell.n_unpriced_historical
            else ""
        )
        basis = f"no priced past result of {condition} is in scope {quote.scope_id!r}{unpriced}"
        template = host.storage.load_template(quote.template_id, quote.scope_id)
        if template is None or template.revision == 1:
            return or_borrowed(quote, template, launched, basis, scope_runs)
        # A revision a reset wrote prices from the one before it while the step leaves what an arm spends alone
        # (_PRICING_UNCHANGED). Its results only predict the cost; analysis never pools two revisions.
        later = template
        walked: list[EvalTemplate] = []
        while (earlier := _predecessor(host, later)) is not None:
            if changed := _pricing_changes(earlier, later):
                return or_borrowed(
                    quote,
                    template,
                    launched,
                    f"{basis}; revision {earlier.revision} of {template.name!r} cannot price it: the step to "
                    f"revision {later.revision} changed {', '.join(changed)}",
                    scope_runs,
                    walked,
                )
            earlier_cell, earlier_runs = priced_history(quote, earlier.id, scope_runs)
            if earlier_cell.predicted is not None:
                return priced(
                    earlier_cell,
                    earlier_cell.predicted,
                    f"revision {earlier.revision} ({earlier.id!r}) {launched}",
                    earlier_runs,
                    drawn_on=f"priced from revision {earlier.revision} of {template.name!r}: this revision has no "
                    f"priced result yet; {_PRICING_UNCHANGED}; ",
                )
            walked.append(earlier)
            later = earlier
        if later is template:
            return or_borrowed(
                quote,
                template,
                launched,
                f"{basis}; the store holds no one revision {template.revision - 1} of {template.name!r} to draw on",
                scope_runs,
            )
        earlier_revisions = (
            f"revision {later.revision}"
            if later.revision == template.revision - 1
            else f"revisions {later.revision}-{template.revision - 1}"
        )
        return or_borrowed(
            quote,
            template,
            launched,
            f"{basis}, nor of {earlier_revisions} of {template.name!r}, which would price it with {_PRICING_UNCHANGED}",
            scope_runs,
            walked,
        )

    return price


def _largest_judging_hold(runs: Iterable[EvalRun]) -> float | None:
    """The most one judge phase of any of ``runs`` asked its run's cap to hold: what each recorded, or, for a run stored
    before runs did, the hold its cap refused; ``None`` where none says."""
    holds = [
        hold
        for run in runs
        for hold in (
            run.largest_judging_hold_usd,
            *(stop.refusal.hold for stop in run.budget_stops or () if stop.refusal is not None),
        )
        if hold is not None
    ]
    return max(holds, default=None)


#: What a revision step must leave equal for an earlier revision's priced results to price a later revision's arm,
#: as an estimate's basis states it. The launch conditions are matched run by run as for the revision's own history
#: (the candidate model, cassette mode, each scored dim's judge model, the simulator model and the apparatus
#: settings); the template's are compared across the step (:func:`_pricing_shape`). The case count is not: a price
#: is per-observation cost scaled to the arm's own planned cases. Wording is not either (intent, descriptions, a
#: dim's guide, the kind's spec, the cases' content), as a judge config's prompt is not matched against history.
_PRICING_UNCHANGED = (
    "model, judge, simulator and apparatus unchanged (the candidate model, cassette mode, each scored dimension's "
    "judge model, simulator model and apparatus settings, and the template's candidate kind, judged dimensions with "
    "their judge pins, conversation shape, world seed and allowed tools)"
)


def _pricing_shape(template: EvalTemplate) -> dict[str, object]:
    """What of a template moves what a run of it spends beyond its launch conditions, by the name a basis gives it."""
    conversation = template.conversation
    return {
        "the candidate kind": template.candidate_kind,
        "the judged dimensions or their judge pins": sorted((dim.name, dim.judge or "") for dim in template.rubric),
        "the conversation shape": None
        if conversation is None
        else (
            [actor.id for actor in conversation.actors],
            [(r.turn, r.dimension) for r in conversation.world_rounds],
            conversation.turn_scheduler,
            conversation.max_speakers_per_round,
            conversation.max_turns,
            conversation.sessions,
        ),
        "the world seed": template.world_seed.model_dump(mode="json"),
        "the allowed tools": template.tools_allowed,
    }


def _pricing_changes(earlier: EvalTemplate, later: EvalTemplate) -> list[str]:
    """What of :func:`_pricing_shape` a revision step changed; empty when the earlier revision's results price."""
    before, after = _pricing_shape(earlier), _pricing_shape(later)
    return [name for name in before if before[name] != after[name]]


def _predecessor(host: EvalHost, template: EvalTemplate) -> EvalTemplate | None:
    """The revision a reset superseded with ``template``: its name's record one revision earlier, when there is one."""
    if template.revision <= 1:
        return None
    earlier = [
        stored
        for stored in host.storage.query_templates(template.scope_id)
        if stored.name == template.name and stored.revision == template.revision - 1
    ]
    return earlier[0] if len(earlier) == 1 else None


def _sibling_shape_changes(sibling: EvalTemplate, template: EvalTemplate) -> list[str]:
    """What of a sibling template moves what a run of it spends otherwise than ``template``: its pricing shape
    (:func:`_pricing_shape`) and its kind spec, which between two templates of one kind is often exactly what differs
    (a larger table the candidate or a judge reads), and whose bearing on cost the engine cannot tell. Empty when the
    sibling's priced results price ``template``'s arm, case for case.

    :param sibling: The sibling template.
    :param template: The arm's template.
    :return: Each difference, by the name a basis gives it.
    """
    changed = _pricing_changes(sibling, template)
    if dict(sibling.kind_spec) != dict(template.kind_spec):
        changed.append("the kind spec")
    return changed


def _sibling_differences(run: EvalRun, quote: ArmQuote) -> list[str]:
    """The launch conditions a sibling template's ``run`` differs from ``quote``'s arm in, its subject and overlays
    among them: a borrowed price crosses templates and nothing else (:func:`_launch_differences`, then the subject and
    the overlays).

    :param run: A run of a sibling template.
    :param quote: The arm being priced.
    :return: Each condition that differs; empty when the run was launched as the arm will be, on its subject.
    """
    differences = _launch_differences(run, quote)
    subject = run.subject_snapshot.subject_id
    if subject != quote.subject_id:
        differences.append(f"subject ({subject!r} there, {quote.subject_id!r} here)")
    if dict(run.overlays) != dict(quote.overlays):
        differences.append(f"overlays ({dict(run.overlays)!r} there, {dict(quote.overlays)!r} here)")
    return differences


#: The grouped count :func:`_priced_runs` reads: each run's results, and how many of them carry no ``cost_usd``.
_PRICED_COUNTS: Mapping[str, GroupMeasure] = MappingProxyType(
    {"results": ("count", None), "unpriced": ("count_null", "cost_usd")}
)

#: The most runs one grouped count of :func:`_closest_priced` names. A host's store may read every result of every run
#: it names to answer one (a store that reads each path out of each result's whole document does), so a statement costs
#: what its runs hold. A count over every candidate run of a scope's history passed a host's statement timeout once that
#: history grew. Asked a few runs at a time, closest first, the read stops at the batch holding the closest priced run,
#: which is most often the first. Eight keeps each statement to a handful of runs' results while a few statements still
#: cover a long history that holds no priced run.
_PRICED_PROBE_RUNS = 8


def _priced_runs(host: EvalHost, scope_id: str, runs: Sequence[EvalRun]) -> frozenset[str]:
    """Which of ``runs`` hold a priced result (one whose ``cost_usd`` is set), from one grouped count of their results
    by run: no result is hydrated, and of each only its run and its cost are read. A count costs what its runs hold, so
    callers name a bounded batch (:data:`_PRICED_PROBE_RUNS`). A run that recorded whether its results are priced
    (``EvalRun.results_priced``) is answered from its own document and not counted.

    :param host: The host whose store holds the results.
    :param scope_id: The scope the runs live in.
    :param runs: The runs to ask about. None to count asks the store nothing.
    :return: The ids of those holding a priced result.
    """
    recorded = frozenset(run.id for run in runs if run.results_priced)
    unrecorded = [run.id for run in runs if run.results_priced is None]
    if not unrecorded:
        return recorded
    groups = host.storage.result_groups(unrecorded, scope_id, by=("eval_run_id",), measures=_PRICED_COUNTS).groups
    return recorded | {group["eval_run_id"] for group in groups if group["results"] > group["unpriced"]}


def _closest_priced(
    host: EvalHost, scope_id: str, runs: Sequence[EvalRun], differences_of: Callable[[EvalRun], list[str]]
) -> tuple[EvalRun, list[str]] | None:
    """The closest of ``runs`` holding a priced result, with what it differs from the arm in; ``None`` when none holds
    one.

    **The answer is the one a count over every run gives.** The closest differs in the fewest conditions, and is the
    first in ``runs``' order among as few. **What it reads is bounded by that answer, not by how many runs there
    are.** Every run's differences come off its own document, and so does whether it is priced, for a run that recorded
    it (``EvalRun.results_priced``). The runs that did not are counted in that order (:func:`_priced_runs`),
    :data:`_PRICED_PROBE_RUNS` at a time, and only those standing before the closest run recorded as priced: no run
    after it can be closer, so a history that records it costs no read. The read stops at the first batch holding
    a priced run. Only where no run is priced is every unrecorded run asked about, a batch at a time.

    :param host: The host whose store holds the results.
    :param scope_id: The scope the runs live in.
    :param runs: The candidate runs, in the order the scope's listing gave them.
    :param differences_of: A run's differences from the arm (:func:`_launch_differences` or
        :func:`_sibling_differences`).
    :return: The closest priced run and its differences, or ``None``.
    """
    # A stable sort on the count alone keeps the listing's order among runs differing in as many conditions.
    ranked = sorted(
        ((differences_of(run), run) for run in runs if run.results_priced is not False), key=lambda pair: len(pair[0])
    )
    recorded = next((place for place, (_differences, run) in enumerate(ranked) if run.results_priced), None)
    if recorded is not None:
        del ranked[recorded + 1 :]
    for start in range(0, len(ranked), _PRICED_PROBE_RUNS):
        batch = ranked[start : start + _PRICED_PROBE_RUNS]
        priced_runs = _priced_runs(host, scope_id, [run for _differences, run in batch])
        for differences, run in batch:
            if run.id in priced_runs:
                return run, differences
    return None


def _launch_differences(run: EvalRun, quote: ArmQuote) -> list[str]:
    """The launch conditions ``run`` was launched under otherwise than ``quote``'s arm will be, beside its template.

    :param run: A run from the scope's history.
    :param quote: The arm being priced.
    :return: Each condition that moves what a run spends and differs, as ``<condition> (<run's> there, <arm's> here)``
        — the judges and the simulator by the models that ran, not by what the launch named. Empty when the run was
        launched as the arm will be.
    """
    judges = dict(quote.judge.effective_judges) if quote.judge is not None else None
    pairs: list[tuple[str, object, object]] = [
        ("candidate model", run.candidate_model, quote.candidate_model),
        ("cassette mode", run.cassette_mode, quote.cassette_mode),
        ("judge", run.effective_judges, judges),
        ("simulator", run.simulator_model, quote.simulator_model),
        # The host's settings alone: which set-up of its arm a run was moves nothing it spends.
        (
            "apparatus settings",
            first_setup_settings(run.apparatus_settings),
            first_setup_settings(quote.apparatus_settings),
        ),
    ]
    return [f"{name} ({there!r} there, {here!r} here)" for name, there, here in pairs if there != here]


def _completeness(disclosures: Mapping[str, str], n_degraded: int | None = None) -> list[str]:
    """The runs that measured less than they promised, one line each."""
    if not disclosures:
        return []
    weight = f" ({n_degraded} observation(s) from them)" if n_degraded is not None else ""
    return [f"incomplete runs{weight}:", *(f"- {run_id}: {sentence}" for run_id, sentence in disclosures.items())]


def _predicted(forms: PageForms, metric: str, predicted: PredictedValue | None, n_unplanned: int | None = None) -> str:
    """A prediction, set apart from the observation it sits beside, and how much of that observation the plan made."""
    if predicted is None:
        return ""
    population = (
        " — the observed cost here is history the plan did not make (it names no launched run)"
        if n_unplanned is None
        else f" — {n_unplanned} observation(s) here are from runs the plan did not make"
        if n_unplanned
        else ""
    )
    band = (
        f" [{forms.lone(predicted.interval_low, measure=metric).text}, "
        f"{forms.lone(predicted.interval_high, measure=metric).text}]"
        if predicted.interval_low is not None and predicted.interval_high is not None
        else ""
    )
    return f"; predicted {forms.lone(predicted.value, measure=metric).text}{band} ({predicted.method_id}){population}"


def pivot_text(table: PivotTable) -> str:
    """A pivot as text: what was computed, each cell with its denominators, and every caveat the table carries."""
    forms = PageForms.off_page()
    lines = [
        f"pivot of {measure_title(table.metric)} by {table.row_factor} (rows) x {table.column_factor} (columns), "
        f"{table.weighting}: {table.n_observations} observation(s), {table.n_filtered_out} filtered out",
        f"formula: {table.formula}",
    ]
    if table.narrowed_read_disclosure:
        lines.append(table.narrowed_read_disclosure)
    for cell in table.cells:
        spread = f", sem {forms.lone(cell.sem, measure=table.metric).text}" if cell.sem is not None else ""
        unmeasured = f", {cell.n_unmeasured} unmeasured" if cell.n_unmeasured else ""
        # A cell's compositions are worth a reader's eye only where the table's differ; otherwise they repeat.
        roles = (
            "; cost over " + " | ".join("+".join(roles) for roles in cell.cost_compositions)
            if table.cost_compositions_differ and cell.cost_compositions
            else ""
        )
        versions = "".join(
            f"; pools {key} versions {', '.join(f'v{version}' for version in found)}"
            for key, found in cell.identity_versions.items()
        )
        basis = (
            f"; meaned over {_basis_sets(cell.composite_basis.model_dump())}"
            if table.composite_bases_differ and cell.composite_basis is not None
            else ""
        )
        served = (
            f"; answered by {_served(cell.served_models.model_dump())}"
            if cell.served_models is not None and cell.served_models.state != "one"
            else ""
        )
        withheld = f"; withheld: it {cell.withheld}" if cell.withheld else ""
        substituted = f"; {cell.substitution_disclosure}" if cell.substitution_disclosure else ""
        lines.append(
            # one line: a decided figure's text (PageForms) holds no line break
            f"- {cell.row} / {cell.column}: {forms.lone(cell.value, measure=table.metric).text} ({cell.status}; n={cell.n}, "
            f"{cell.n_cases} case(s){spread}{unmeasured}){roles}{basis}{versions}{served}{withheld}{substituted}"
            f"{_predicted(forms, table.metric, cell.predicted, cell.n_unplanned)}"
        )
    if not table.cells:
        lines.append("- no cells")
    for flag in table.simpsons_flags:
        lines.append(
            f"Simpson's reversal: pooled, {flag.pooled_leader} reads higher of {flag.column_a} vs {flag.column_b}, "
            f"but {flag.rows_disagreeing} row(s) order them the other way ({', '.join(flag.disagreeing_rows)}) "
            f"against {flag.rows_agreeing} that agree — orders of point values, none tested; do not read the pooled "
            "order as a ranking"
        )
    if table.cost_compositions_differ:
        lines.append(
            "cost compositions differ: these dollars were not all summed over the same roles, so a cheaper cell "
            "may only have priced fewer things — each cell names what it covered"
        )
    if table.composite_bases_differ:
        lines.append(
            "ragged composite: these composites were not all meaned over the same dimensions, so a difference "
            "between cells may be a difference in what was averaged — each cell names the sets it pooled"
        )
    if table.cassette_mode_disclosure:
        lines.append(table.cassette_mode_disclosure)
    if table.identity_pooling_disclosure:
        lines.append(table.identity_pooling_disclosure)
    if table.served_model_disclosure:
        lines.append(table.served_model_disclosure)
    if table.unplaced_predicted_models:
        lines.append(f"planned and in no cell here: {', '.join(table.unplaced_predicted_models)}")
    lines += exclusion_lines(table.exclusions)
    lines += _completeness(table.completeness_disclosures, table.n_degraded_observations)
    return "\n".join(lines)


def history_text(result: HistoryResult) -> str:
    """A history as text: each contestant's series, oldest first, with each step's verdict and its test."""
    forms = PageForms.off_page()
    direction = {True: "higher is better", False: "lower is better", None: "no better direction"}
    lines = [
        f"history of {result.metric} ({direction[result.higher_is_better]}), {result.weighting}: "
        f"{len(result.series)} series over {result.n_results} result(s), {result.n_filtered_out} filtered out",
        f"formula: {result.formula}",
        f"regression thresholds: min absolute change {forms.lone(result.min_absolute_change, measure=result.metric).text}, "
        f"min relative change {forms.lone(result.min_relative_change, measure=result.metric).text}",
        (
            "equivalence margin: none declared for this measure, so no step can read equivalent; "
            "not_separated says the data cannot tell a move from noise, never that nothing changed"
            if result.equivalence_margin is None
            else f"equivalence margin: ±{forms.lone(result.equivalence_margin, measure=result.metric).text} (the measure's declared "
            f"materiality threshold), but no step can read equivalent: {untested}"
            if (untested := equivalence_untested_reason(result.equivalence_margin, result.measure.value_range))
            else f"equivalence margin: ±{forms.lone(result.equivalence_margin, measure=result.metric).text} (the measure's declared "
            "materiality threshold); a step reads equivalent only when shown inside it"
        ),
    ]
    if result.narrowed_read_disclosure:
        lines.append(result.narrowed_read_disclosure)
    if result.attribution_disclosure:
        lines.append(result.attribution_disclosure)
    if result.identity_span_disclosure:
        lines.append(result.identity_span_disclosure)
    if result.contended_latency_disclosure:
        lines.append(result.contended_latency_disclosure)
    for series in result.series:
        lines.append(f"## {series.model} — subject {series.subject_label or series.subject_id}")
        if series.identity_version_disclosure:
            lines.append(series.identity_version_disclosure)
        mixed = series.served_models is not None and series.served_models.state != "one"
        if series.served_models is not None and (sentence := series.served_models.disclosure()):
            lines.append(f"this series {sentence}")
        previous_basis: CompositeBasis | None = None
        previous_label: str | None = None
        for point in series.points:
            flag = point.regression
            verdict = f"; {flag.label} vs previous ({flag.test})" if flag is not None else ""
            baseline = (
                " (baseline)"
                if point.is_baseline
                else f", {forms.lone(point.delta_from_baseline, signed=True, measure=result.metric).text} from baseline"
            )
            epoch = ", suite changed here" if point.epoch_boundary else ""
            if point.split_on:
                # A boundary the series is not read across: no verdict for the step, a fresh baseline after it.
                apart = " and ".join(word.replace("_", " ") for word in point.split_on)
                epoch += f", {apart} apart from the previous run here: no step is read across it"
            if point.epoch_boundary and (point.epoch_label or previous_label):
                epoch += f" ({previous_label or 'no named case set'} to {point.epoch_label or 'no named case set'})"
            previous_label = point.epoch_label
            short = f"; {point.completeness_disclosure}" if point.completeness_disclosure else ""
            ragged = (
                f"; {point.composite_basis.disclosure()}"
                if point.composite_basis is not None and point.composite_basis.ragged
                else ""
            )
            if (
                point.composite_basis is not None
                and previous_basis is not None
                and point.composite_basis.bases != previous_basis.bases
            ):
                ragged += f"; composite basis changed here, to {_basis_sets(point.composite_basis.model_dump())}"
            previous_basis = point.composite_basis or previous_basis
            # Which model answered each point, wherever the series does not rest on one throughout.
            served = (
                f"; answered by {_served(point.served_models.model_dump())}"
                if mixed and point.served_models is not None
                else ""
            )
            lines.append(
                # one line: a decided figure's text (PageForms) holds no line break
                f"- {point.created_at} {point.run_id}: {forms.lone(point.value, measure=result.metric).text} (n={point.n}, "
                f"{point.n_cases} case(s)){baseline}{epoch}{verdict}{short}{ragged}{served}"
            )
    if not result.series:
        lines.append("- no series")
    lines += exclusion_lines(result.exclusions)
    return "\n".join(lines)


def estimate_text(estimate: LaunchEstimate) -> str:
    """An estimate as text: the launch priced, each arm's price and outcome, and the total."""
    forms = PageForms.off_page()
    grid = (
        f"{estimate.hypothetical_case_count} case(s) (hypothetical)"
        if estimate.hypothetical_case_count is not None
        else (f"{estimate.n_variations} generated case(s)" if estimate.n_variations else "its stored cases")
    )
    cap = (
        f"each arm capped at {forms.money_limit(estimate.cap_usd).text} ({estimate.cap_origin})"
        if estimate.cap_usd is not None
        else "no cap in force"
    )
    lines = [
        f"estimate: template {estimate.template_id}, subject {estimate.subject_id}, {grid} x k_runs {estimate.k_runs}, "
        f"cassette mode {estimate.cassette_mode}, spend mode {estimate.spend_mode}; {cap}"
    ]
    # Each arm's skipped served-model check is told under its arm below; the rest, what the kind disclosed, up here.
    under_arms = {notice for arm in estimate.arms for notice in arm.served_check_skipped}
    lines += [f"note: {notice}" for notice in estimate.notices if notice not in under_arms]
    for arm in estimate.arms:
        figure = (
            f"cap figure {forms.money_limit(arm.predicted_usd).text}"
            + (f" (central {forms.money_limit(arm.central_usd).text})" if arm.central_usd is not None else "")
            if arm.predicted_usd is not None
            else "unpriced"
        )
        if arm.method_id == BORROWED_PREDICTION_METHOD:
            # Up front, beside the figure: a budgeting figure from other templates, which no reading may take as one.
            figure += ", borrowed from sibling templates"
        # one line: an arm's description is its repr'd model and template id and its counts (run.launch)
        lines.append(f"- {arm.described}: {figure} — {arm.outcome}; {arm.basis}")
        if arm.call_ceiling_estimate:
            lines.append(
                "  its cap is checked against estimated rates: its largest call is bounded on rates the host's "
                "pricer does not guarantee"
            )
        lines += _finishing_cap_lines(forms, arm, estimate.cap_usd)
        lines += [f"  {notice}" for notice in arm.served_check_skipped]
        if arm.refusal is not None:
            lines.append(f"  refused: {arm.refusal}")
            lines.append(f"  remedy: {arm.remedy}")
    if estimate.total_predicted_usd is None:
        lines.append("total cap figure: none — an arm has no prediction, so no total is the launch's")
    else:
        lines.append(f"total cap figure: {forms.money_limit(estimate.total_predicted_usd).text}")
    lines.append("would launch" if estimate.would_launch else "would be refused")
    if estimate.detectable_effect is not None:
        lines += detectable_effect_lines(estimate.detectable_effect)
    return "\n".join(lines)


def _finishing_cap_lines(forms: PageForms, arm: ArmEstimate, cap_usd: float | None) -> list[str]:
    """What cap a judged arm's run finishes under, what sets it, and whether the launch's is below it; nothing for an arm
    with no judge, with no prediction, or that no cap would launch."""
    if arm.finishing_cap_usd is None or arm.predicted_usd is None:
        return []
    figure = forms.money_limit(arm.finishing_cap_usd).text
    if arm.finishing_cap_lower_bound:
        return [
            "  to finish it needs a cap above its cap figure, by the most one trial's judging could be billed, which no run "
            "it is priced from recorded"
        ]
    if arm.judging_hold_usd is None:
        return []
    needs = (
        f"the cap figure, and {forms.money_limit(arm.judging_hold_usd).text} for the most one trial's judging was "
        "reserved at in the runs it is priced from"
    )
    if arm.call_ceiling_usd is not None and arm.call_ceiling_usd > arm.predicted_usd + arm.judging_hold_usd:
        needs = f"the most one of its calls is reserved at, which is more than {needs}"
    line = f"a cap of {figure} lets it finish: {needs}"
    if arm.host_ceiling_usd is not None and arm.finishing_cap_usd > arm.host_ceiling_usd:
        line += f"; the host's ceiling is {forms.money_limit(arm.host_ceiling_usd).text}, and a launch cannot name a cap above it"
    if cap_usd is not None and cap_usd < arm.finishing_cap_usd and arm.outcome != "refused":
        line += f"; under its {forms.money_limit(cap_usd).text} cap it may stop before its last trials"
    return under(line, "  ")


def detectable_effect_lines(block: DetectableEffects) -> list[str]:
    """A launch's power pre-flight as text: one line per reading, then what every line assumes."""
    forms = PageForms.off_page()
    head = (
        f"detectable difference on every other reading ({forms.lone(100 * block.power).text}% power, paired t-test, "
        f"Holm over {block.family_size} comparison(s) so α/m = {forms.lone(block.per_comparison_alpha).text}):"
        if block.lead is not None
        else f"detectable difference ({forms.lone(100 * block.power).text}% power, paired t-test, Holm over "
        f"{block.family_size} comparison(s) so α/m = {forms.lone(block.per_comparison_alpha).text}):"
    )
    if block.cannot_estimate is not None:
        return [head, f"- cannot estimate: {block.cannot_estimate}"]
    lines = [block.lead] if block.lead is not None else []
    if block.pass_rate is not None and block.pass_rate.delta is None:
        lines.append(f"pass rate: cannot estimate what it could detect: {block.pass_rate.cannot_estimate}")
    lines.append(head)
    for effect in block.effects:
        runs = ", ".join(effect.run_ids)
        if effect.delta is None:
            lines.append(f"- {effect.name}: cannot estimate: {effect.cannot_estimate} (from runs {runs})")
            continue
        lines.append(
            # one line: a decided figure's text (PageForms) holds no line break
            f"- {effect.name}: with {block.n_cases} cases and {block.k_runs} repeats this campaign can detect "
            f"Δ ≥ {forms.lone(effect.delta, measure=effect.name, kind=effect.reading).text} (from runs {runs}; "
            + (
                "between-arm case spread measured on earlier paired runs)"
                if effect.basis == "paired_runs"
                else "no earlier paired runs, so two arms' case levels are taken as unrelated)"
            )
            + (
                "; a rate: its bounded interval must exclude zero too, so a difference this size needs more cases"
                if effect.rate and not effect.yes_no
                else ""
            )
        )
    lines.append(f"assumes: {block.assumptions}")
    return lines


def export_text(export: ScoreExport, *, next_call: str | None = None) -> str:
    """An export as text: a line of its row count and what it left out, its page, then the body itself.

    :param export: The export.
    :param next_call: How the calling surface spells the call that reads the next page, set under the page's lines;
        ``None`` names none.
    :return: The text.
    """
    lines = [f"export ({export.format}, {export.n_records} row(s))"]
    lines += exclusion_lines(export.exclusions)
    lines += _completeness(export.completeness_disclosures)
    page = export.page
    if page is not None:
        total = page.runs_before + len(page.run_ids) + page.runs_after
        held = (
            f"runs {page.runs_before + 1}-{page.runs_before + len(page.run_ids)} of {total}"
            if page.run_ids
            else f"no runs, of {total}"
        )
        if page.case_ids is not None:
            cases = page.cases_before + len(page.case_ids) + page.cases_after
            held = (
                f"run {page.runs_before + 1} of {total}, its cases "
                f"{page.cases_before + 1}-{page.cases_before + len(page.case_ids)} of {cases}"
            )
        lines.append(f"page: {held}, oldest first; at most {page.result_ceiling} results a page")
        unread = [
            f"{count} {what}"
            for count, what in (
                (page.archived_runs, "archived run(s)"),
                (page.runs_outside_status, "run(s) of another status"),
            )
            if count
        ]
        if unread:
            lines.append("left out, not read: " + ", ".join(unread))
        if page.next_after_run_id is not None and next_call is not None:
            lines.append(next_call)
    return "\n".join(lines) + "\n\n" + export.body


def _basis_sets(basis: Mapping[str, Any] | None) -> str:
    """A pooled composite's dimension sets, as text: ``{a, b} | {c}``, marked ragged when there are several."""
    if not basis:
        return "nothing"
    sets = " | ".join("{" + ", ".join(dims) + "}" for dims in basis.get("bases", [])) or "{}"
    return f"{sets} (ragged)" if basis.get("ragged") else sets


def _served(reading: Mapping[str, Any] | None) -> str:
    """A served-model reading as text: the models the responses named, and its state where that is not one."""
    if not reading:
        return "no candidate call"
    models = ", ".join(reading.get("served_models", [])) or "no named model"
    if reading.get("state") == "unrecorded":
        return f"{models} ({reading.get('n_unrecorded')} of {reading.get('n_results')} result(s) unrecorded)"
    return models if reading.get("state") == "one" else f"{models} (pooled)"


#: The two readings two runs compared state, by the measure the ledger holds each under: the mean judged composite,
#: and pass^k, which reads how each trial ended.
_COMPOSITE = "composite"
_PASS_HAT_K = "pass_hat_k"


def runs_compared_text(compared: RunsCompared) -> str:
    """Two runs compared as text: the arms, each reading with its delta and test, then every disclosure."""
    forms = PageForms.off_page()
    view = compared.comparison
    arm: Mapping[str, Any] = view.get("comparison", {}).get("arm", {})
    paired = bool(arm.get("paired"))
    criteria = {*arm.get("pass_criteria_a", []), *arm.get("pass_criteria_b", [])}
    checks = {*arm.get("pass_checks_a", []), *arm.get("pass_checks_b", [])}
    label = pass_threshold_label(
        arm.get("k"),
        view.get("rubric_threshold", DEFAULT_PASS_THRESHOLD),
        criteria=sorted(criteria),
        checks=sorted(checks),
    )
    untested = arm.get("composite_untested_reason")
    if untested is not None:
        # No test ran, so there is no pairing to state and no composite to set beside it — said, never a test
        # "paired over 0 cases" or a delta between two absent numbers.
        composite = f"mean composite: none — no paired cases: {untested}"
    else:
        composite = (
            f"mean composite: {forms.lone(arm.get('composite_a'), measure=_COMPOSITE, kind='judged').text} vs "
            f"{forms.lone(arm.get('composite_b'), measure=_COMPOSITE, kind='judged').text} "
            f"(delta {forms.lone(arm.get('composite_delta'), signed=True, measure=_COMPOSITE, kind='judged').text}; "
            + (f"paired over {arm.get('n_pairs')} shared case(s)" if paired else "unpaired: no case scored in both")
            + "), "
            + format_significance(
                significant=arm.get("significant"),
                paired=paired,
                p=arm.get("p"),
                effect=arm.get("hedges_g"),
                n=arm.get("n_pairs"),
                hedges=True,
            )
        )
    lines = [
        f"run {compared.baseline_run_id} ({arm.get('model_a')}) against run {compared.candidate_run_id} "
        f"({arm.get('model_b')})",
        f"{label}: {forms.pass_k(_PASS_HAT_K, arm.get('pass_hat_k_a'), kind='trial').text} vs "
        f"{forms.pass_k(_PASS_HAT_K, arm.get('pass_hat_k_b'), kind='trial').text} "
        f"(delta {forms.pass_k_change(_PASS_HAT_K, arm.get('pass_hat_k_delta'), kind='trial').text}; "
        f"{arm.get('pass_hat_k_n_cases_a')} vs {arm.get('pass_hat_k_n_cases_b')} case(s))",
        composite,
    ]
    for run_id, key in (
        (compared.baseline_run_id, "pass_hat_k_unmeasured_reason_a"),
        (compared.candidate_run_id, "pass_hat_k_unmeasured_reason_b"),
    ):
        if arm.get(key):
            lines.append(f"pass^k of run {run_id} is unmeasured: {arm[key]}")
    if arm.get("served_models_a") is not None or arm.get("served_models_b") is not None:
        lines.append(
            f"served models: run {compared.baseline_run_id} {_served(arm.get('served_models_a'))}; "
            f"run {compared.candidate_run_id} {_served(arm.get('served_models_b'))}"
        )
    if view.get("composite_comparability"):
        lines.append(str(view["composite_comparability"]))
    if arm.get("composite_bases_differ"):
        lines.append(
            "composite bases differ: "
            + "; ".join(
                f"run {run_id} meaned over {_basis_sets(arm.get(key))}"
                for run_id, key in (
                    (compared.baseline_run_id, "composite_basis_a"),
                    (compared.candidate_run_id, "composite_basis_b"),
                )
            )
            + " — the delta is partly a difference in what was averaged, not only in what was measured"
        )
    lines += _completeness(compared.completeness_disclosures)
    lines += [
        sentence for sentence in (compared.measurement_window_disclosure, compared.cassette_mode_disclosure) if sentence
    ]
    return "\n".join(lines)


def runs_bisected_text(bisected: RunsBisected) -> str:
    """Two runs' inputs split as text: each difference with both values, each undecided input, then every disclosure."""
    details = bisected.details
    lines = [
        f"run {bisected.baseline_run_id} against run {bisected.candidate_run_id}: {len(bisected.differs)} input(s) "
        f"differ, {len(bisected.same)} the same, {len(bisected.unknown)} undecided"
    ]
    for heading, names in (
        ("differs", bisected.differs),
        ("undecided (one run or both recorded nothing)", bisected.unknown),
    ):
        if names:
            lines.append(f"{heading}:")
            lines += [f"- {name}: {details[name]['a']!r} vs {details[name]['b']!r}" for name in names]
    if bisected.same:
        lines.append("same: " + ", ".join(bisected.same))
    lines += _completeness(bisected.completeness_disclosures)
    if bisected.measurement_window_disclosure:
        lines.append(bisected.measurement_window_disclosure)
    return "\n".join(lines)


__all__ = [
    "ArmEstimate",
    "DETECTABLE_EFFECT_ASSUMPTIONS",
    "DetectableEffect",
    "DetectableEffects",
    "LAUNCH_PRICER_METHOD",
    "LaunchEstimate",
    "RunsBisected",
    "RunsCompared",
    "detectable_effect_lines",
    "detectable_effects",
    "estimate_text",
    "export_text",
    "history_text",
    "launch_estimate",
    "pivot_text",
    "runs_bisect",
    "runs_bisected_text",
    "runs_compare",
    "runs_compared_text",
    "scope_export",
    "scope_frontier",
    "scope_history",
    "scope_pivot",
]
