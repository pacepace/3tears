"""A regression found the moment a run completes, handed to the host's sink: :class:`RegressionWatch`.

:func:`~threetears.evals.ops.scope_history` finds a regression only when someone reads for it. A
:class:`RegressionWatch` reads for it when a run ends: handed to a
:class:`~threetears.evals.run.launch.LaunchHost` as its ``on_run_end`` hook, it checks each measure the
host names against the completed run's contestant history, and hands every regression on the step INTO that
run to the host's :class:`RegressionSink`. The engine delivers nothing itself: no watch, or a watch whose
sink drops what it is given, and nobody hears.

**The test is the history's own.** Each measure is read through :func:`~threetears.evals.ops.scope_history`
with the watch's thresholds and its default ``completed`` population, so an alert is exactly the flag that
lens would show on that point (:class:`~threetears.evals.analysis.RegressionFlag`, carried whole: its label,
delta, p, test and thresholds). Only a ``regressed`` label is delivered.

**Which runs are checked.** Only a run whose recorded status is ``completed``: the history series completed
runs, so a run that ended any other way is not a point on it and has no step to check. Only the step into
the completed run is delivered — the step out of it into a later run, where one exists, was that later run's
to report.

**Which step.** Called as a run-end hook, the step is from the contestant's previous completed run in the subject's
history, whoever launched it. Called with ``against`` (a schedule's tick names its previous completed run's), the
step is from those runs alone: the series is read over them and the run, so a hand launch or another schedule's run
of the same contestant in between is never what the run is compared with.

**Which measures fire.** A code-graded measure (:func:`~threetears.evals.kernel.metrics.is_code_graded`)
fires on its flag. A judged measure — the composite, either dual axis, or a host measure whose family a judge
grades — fires only when every judge behind the step's scores, on both runs, is ``calibrated``
(:mod:`~threetears.evals.kernel.evidence_tiers`, read over the scope's calibration ratings and judge
repeats). An alert on an uncalibrated score is worse than none, so the check withholds it. A judge-graded host
measure names no rubric dimension the engine can look a judge up by, so it never fires.

**What was not checked is said, never left silent** (:class:`WatchReading`): every step on judges that are not
calibrated, whether or not it moved, so the report says nothing of the move; a latency measure whose run has no step
because its latency was read under concurrency and withheld; and, from :meth:`RegressionWatch.watch_run`, every
measure of a watch whose history read was refused. Each is logged at WARNING (ERROR for a refusal) naming the
measure, and returned, so a schedule hands it on as an ``unwatched`` outcome. A watch that found nothing is then never
mistaken for one that looked.

**A judged step's tiers are read over every run that can name its judges.** A rating or a judge repeat on an earlier
run calibrates the same judge as one on the step, so the read is never narrowed to the step's runs. Where every judged
measure watched is a rubric dimension or a dual axis, the runs never judged on one of them are left out.

**The history is read for the run's own subject.** Every series the watch alerts on is one of the run's
contestants, so it reads that subject's history: in a scope past the read tier's budget
(:data:`~threetears.evals.analysis.reads.READING_BUDGET`) the run is still checked when its subject fits, reading
that subject's runs alone. A judged step's judges are then tiered on that subject's results alone, and its alert
says so (``narrowed_read_disclosure``). When the subject alone is past the budget, the history is refused and the
watch checks nothing on the run: :meth:`RegressionWatch.check` raises the refusal to its caller, and the hook, which
nobody waits on, logs at ERROR that nothing was checked and that nothing narrower exists. The run is untouched.

**A sink that fails changes nothing.** Each alert is delivered on its own: a sink that raises is logged and
the next alert is still delivered, and neither can reach the run, whose status was recorded before any check
began (:class:`~threetears.evals.run.jobs.RunEndHook`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Protocol

from pydantic import Field

from threetears.evals.analysis.agreement import (
    JudgeKey,
    judge_agreement,
    judge_evidence_tiers,
    judge_key,
    judge_self_agreement,
    tier_for_judges,
)
from threetears.evals.analysis import reads as read_tier
from threetears.evals.analysis.reads import hold_to_read_budget, narrowed_read_disclosure
from threetears.evals.analysis.reporting import (
    METRIC_COMPOSITE,
    METRIC_COST_USD,
    METRIC_OUTCOME,
    METRIC_TOTAL_MS,
    METRIC_TRANSCRIPT,
)
from threetears.evals.analysis.lenses.aggregation import resolve_measure_name
from threetears.evals.analysis.lenses.history import (
    HistoryError,
    HistoryResult,
    MeasureSeries,
    RegressionFlag,
    compute_history,
)
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.kernel.evidence_tiers import JudgedEvidenceTier
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.metrics import GradedBy, is_code_graded
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.ops.lenses import scope_history
from threetears.evals.run.reads import list_runs
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import EvalRun, RubricScale

log = get_logger(__name__)

#: The history measures a judge's scores make, each read off the dimensions named here: the composite off every
#: dimension the result was scored on (``None``), a dual axis off its own.
_JUDGED_MEASURES: dict[str, str | None] = {
    METRIC_COMPOSITE: None,
    METRIC_TRANSCRIPT: METRIC_TRANSCRIPT,
    METRIC_OUTCOME: METRIC_OUTCOME,
}

#: Every measure the history series by its own name; any other name a history carries is a host measure or a judged
#: rubric dimension.
_HISTORY_MEASURES: frozenset[str] = frozenset({*_JUDGED_MEASURES, METRIC_COST_USD, METRIC_TOTAL_MS})


class RegressionAlert(EvalBaseModel):
    """One regression the watch found on the step into a completed run: who, which measure, which step, and why.

    ``regression`` is the history's own flag for the step, whole, so the verdict arrives with the test and the
    thresholds it was decided under. ``evidence_tier`` is the weakest tier among the judges behind the step's
    scores on a judged measure (always ``calibrated``: nothing weaker is delivered), and ``None`` on a
    code-graded one, which has no judge.
    """

    scope_id: str = Field(description="The scope the run is in.")
    run_id: str = Field(description="The completed run whose step regressed.")
    previous_run_id: str = Field(description="The run the step is measured from: the series' preceding point.")
    subject_id: str = Field(description="The contestant's subject.")
    subject_label: str = Field(description="The subject as people read it.")
    variant_key: str = Field(description="The contestant's identity within the subject.")
    variant_identity_version: int = Field(description="The identity predicate version that minted the key.")
    model: str = Field(description="The contestant's model label.")
    measure: str = Field(description="The measure that regressed, as the history names it.")
    regression: RegressionFlag = Field(description="The history's verdict on the step, with its test and thresholds.")
    graded_by: GradedBy = Field(description="`code` when code produced the measure; `judge` when a judge did.")
    evidence_tier: JudgedEvidenceTier | None = Field(
        description="On a judged measure, the weakest tier among the step's judges; None on a code-graded one."
    )
    narrowed_read_disclosure: str | None = Field(
        default=None,
        description="On a judged measure whose history was read for the run's subject alone (its scope past the read "
        "tier's budget): that the step's judges were tiered on that subject's results alone. None otherwise.",
    )


class UncheckedMeasure(EvalBaseModel):
    """A watched measure the watch could not check on a run, and why: never silence where a check was asked for.

    Three causes: the step's judges are not calibrated, so no alert on that score may be delivered; the run's latency
    was read under concurrency and withheld, so there is no step to compare; or the check itself failed or was refused.
    """

    measure: str = Field(description="The watched measure, as the watch names it.")
    run_id: str = Field(description="The completed run it was not checked on.")
    variant_key: str | None = Field(
        default=None, description="The contestant it was not checked for; None when no contestant's step was read."
    )
    reason: str = Field(description="Why, in words an operator acts on.")


class WatchReading(EvalBaseModel):
    """What one watch read on one completed run: the regressions it found that may fire, and what it could not check."""

    alerts: list[RegressionAlert] = Field(default_factory=list, description="The regressions, each delivered.")
    unchecked: list[UncheckedMeasure] = Field(
        default_factory=list, description="Each watched measure, per contestant where known, that was not checked."
    )


class RegressionSink(Protocol):
    """The host's delivery of a regression: a page, a message, a ticket. The engine ships none."""

    async def __call__(self, alert: RegressionAlert) -> None:
        """Deliver one regression.

        :param alert: What regressed, on which step, and the verdict behind it.
        """
        ...  # pragma: no cover — protocol


def _graded_by(history: HistoryResult, host: EvalHost) -> GradedBy:
    """Who produced the measure's numbers: a judge for the judged history measures and a rubric dimension, else the
    measure's family."""
    if history.metric in _JUDGED_MEASURES or _is_rubric_dimension(history, host):
        return "judge"
    return "code" if is_code_graded(history.measure, host.profile.measures) else "judge"


def _step_judges(metric: str, results: Iterable[ResultView], *, dimension: bool = False) -> set[JudgeKey]:
    """Every judge behind ``metric`` on ``results``: every scored dimension for the composite, its own axis for a dual
    axis, the dimension's own judges for a rubric dimension (``dimension``), and none for any other measure."""
    if dimension:
        dims: list[str] | None = [metric]
    elif metric in _JUDGED_MEASURES:
        axis = _JUDGED_MEASURES[metric]
        dims = None if axis is None else [axis]
    else:
        return set()
    keys: set[JudgeKey] = set()
    for result in results:
        scored = [score.dim for score in result.judge_scores()] if dims is None else dims
        keys.update(key for dim in scored if (key := judge_key(result, dim)) is not None)
    return keys


def _is_rubric_dimension(history: HistoryResult, host: EvalHost) -> bool:
    """Whether the history series a judged rubric dimension: a name neither this surface's own measure nor the host's."""
    return history.metric not in _HISTORY_MEASURES and host.profile.measures.get(history.metric) is None


@dataclass(frozen=True, kw_only=True)
class RegressionWatch:
    """Checks a completed run's measures against its contestant's history, and delivers each regression.

    A :class:`~threetears.evals.run.jobs.RunEndHook`: hand it to the
    :class:`~threetears.evals.run.launch.LaunchHost` that launches the host's runs (``on_run_end=``). See the
    module docstring for which runs, steps and measures fire.

    :ivar host: The host whose store and vocabulary are read — the launching host's own ``eval_host``.
    :ivar sink: Where each regression is delivered.
    :ivar measures: The measures to track, each one :func:`~threetears.evals.ops.scope_history` accepts. Refused
        when empty or when one cannot be seriesed, here rather than at the first completed run.
    :ivar min_absolute_change: The smallest move a regression counts, in the measure's unit, as the history takes it.
    :ivar min_relative_change: The smallest move relative to the baseline a regression counts, as a fraction.
    :ivar rubric_dimensions: Judged rubric dimensions a measure may name, with the scale each is answered on: the rubric
        of the template the watched runs play (a schedule's), so a dimension no run is scored on yet is admitted here
        and a misspelt one is refused. A run's step on a dimension is tiered by that dimension's own judges, never by
        the others'. Empty admits only the measures :func:`~threetears.evals.ops.scope_history` takes by name.
    """

    host: EvalHost
    sink: RegressionSink
    measures: Sequence[str]
    min_absolute_change: float = 0.0
    min_relative_change: float = 0.0
    rubric_dimensions: Mapping[str, RubricScale] = field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        """Refuse a watch that tracks nothing, a measure the history cannot series, or a negative threshold.

        :raises ValueError: As above.
        """
        if not self.measures:
            raise ValueError("a regression watch tracks at least one measure; name the measures to check")
        if self.min_absolute_change < 0 or self.min_relative_change < 0:
            raise ValueError("a regression threshold is a size of move, so it cannot be negative")
        object.__setattr__(self, "measures", tuple(self.measures))
        for measure in self.measures:
            try:
                compute_history(
                    [],
                    [],
                    metric=measure,
                    archived_run_ids=None,
                    profile=self.host.profile,
                    rubric_dimensions=self.rubric_dimensions,
                )
            except HistoryError as e:
                raise ValueError(f"a regression watch cannot track {measure!r}: {e}") from e

    async def __call__(self, run_id: str, scope_id: str, status: str, *, against: Sequence[str] | None = None) -> None:
        """Check a run that ended, and deliver each regression found, each on its own: :meth:`watch_run`, as a
        run-end hook.

        :param run_id: The run.
        :param scope_id: Its scope.
        :param status: The terminal status recorded. Anything but ``completed`` is not a point on the history.
        :param against: The runs the step is read from, as :meth:`check` takes them; None reads the subject's history.
        """
        if status != "completed":
            return
        await self.watch_run(run_id, scope_id, against=against)

    async def watch_run(self, run_id: str, scope_id: str, *, against: Sequence[str] | None = None) -> WatchReading:
        """Check a completed run, deliver each regression found, each on its own, and say what was not checked.

        Every measure not checked is logged at WARNING with why, and returned, so a caller that hears outcomes (a
        schedule's tick) can hand them on: a watch that finds nothing must never be mistaken for one that looked.

        :param run_id: The completed run.
        :param scope_id: Its scope.
        :param against: The runs the step is read from, as :meth:`check` takes them; None reads the subject's history.
        :return: The alerts delivered, and each measure not checked with why. A refused history read leaves every
            measure of this watch unchecked, named.
        """
        try:
            reading = await run_blocking(
                self.host.blocking_executor, partial(self.read, run_id, scope_id, against=against)
            )
        except ValidationFailedError as refused:
            # The history refused the read: no measure of this watch was checked on this run. In the watch's own
            # words: the history's remedy names a filter the watch already applies, and nothing narrower exists for it.
            if "result_budget" in refused.details:
                why = (
                    f"the history read for this run holds about "
                    f"{refused.details.get('results_returned', refused.details.get('results_estimated'))} results, "
                    f"past its read budget of {refused.details['result_budget']}; there is nothing an operator can "
                    "narrow, since the watch already reads that subject alone"
                )
            else:
                why = f"its history was refused: {refused.message}"
            log.error(
                "eval.regression watch of measures=%s checked nothing on run=%s scope_id=%s: %s, so no regression of "
                "these measures on this run was looked for",
                list(self.measures),
                run_id,
                scope_id,
                why,
            )
            return WatchReading(
                unchecked=[UncheckedMeasure(measure=measure, run_id=run_id, reason=why) for measure in self.measures]
            )
        for alert in reading.alerts:
            try:
                await self.sink(alert)
            except (
                Exception
            ) as undelivered:  # prawduct:ok-broad-except — a sink's failure must not reach the run or the next alert
                # NOSILENT: the run is completed and its record final; a sink failing to deliver is the host's
                # delivery breaking, not the run, and an error_details entry would count it as one of the run's faults.
                contain(
                    undelivered,
                    log=log,
                    what=(
                        f"eval.regression sink failed delivering run={run_id} measure={alert.measure}; "
                        "the next alert is still delivered"
                    ),
                    level="error",
                )
        for unchecked in reading.unchecked:
            log.warning(
                "eval.regression not checked run=%s measure=%s variant=%s: %s",
                run_id,
                unchecked.measure,
                unchecked.variant_key,
                unchecked.reason,
            )
        return reading

    def check(self, run_id: str, scope_id: str, *, against: Sequence[str] | None = None) -> list[RegressionAlert]:
        """The regressions on the step into ``run_id``, over every tracked measure, that may fire: :meth:`read`'s
        alerts.

        :raises ValidationFailedError: As :meth:`read`.
        """
        return self.read(run_id, scope_id, against=against).alerts

    def read(self, run_id: str, scope_id: str, *, against: Sequence[str] | None = None) -> WatchReading:
        """The regressions on the step into ``run_id``, over every tracked measure, that may fire, and each tracked
        measure that could not be checked.

        Synchronous and side-effect free — it reads the store and delivers nothing — so a host can ask it
        directly of a run that has already ended.

        :param run_id: The run whose step to check.
        :param scope_id: Its scope.
        :param against: The completed runs the step is read from: the history is read over these and ``run_id`` alone,
            so each contestant's step is from its run among them. None reads the subject's whole history, the step from
            the contestant's previous completed run of any launch.
        :return: One alert per tracked measure and contestant whose step into the run reads ``regressed`` and may
            fire, in the order the measures were named; and one unchecked measure per contestant whose step stands on
            judges that are not calibrated (whether or not it moved, so the report says nothing of the move), and per
            latency measure with no step into the run because its latency was read under concurrency and withheld.
        :raises ValidationFailedError: The history was refused: the run's subject alone is past the read tier's
            budget; or, for a judged step, the subject's results its evidence tiers read are past it.
        """
        alerts: list[RegressionAlert] = []
        unchecked: list[UncheckedMeasure] = []
        judged_refusal: str | None = None
        tiers = None
        results: list[ResultView] | None = None
        # Every series the watch alerts on is one of this run's contestants, all of the run's own subject, so the
        # history is read for that subject: a scope past the read tier's budget is still checked wherever the subject
        # fits. A run no longer stored reads the whole scope's history.
        run = self.host.storage.load_eval_run(run_id, scope_id)
        subject_id = run.subject_snapshot.subject_id if run is not None else None
        step = None if against is None else self._step_read(run_id, scope_id, against)
        # Whether a judged step's tiers were read on the subject's results alone: as its history read them, or, for a
        # step read over named runs, as a history of the subject would have.
        narrowed: str | None = None
        for measure in self.measures:
            if step is None:
                history = scope_history(
                    self.host,
                    scope_id,
                    metric=measure,
                    min_absolute_change=self.min_absolute_change,
                    min_relative_change=self.min_relative_change,
                    subject_id=subject_id,
                    rubric_dimensions=self.rubric_dimensions,
                )
            else:
                history = self._step_history(step, measure, subject_id)
            graded_by = _graded_by(history, self.host)
            stepped_any = False
            for series in history.series:
                stepped = _step_into(series, run_id)
                if stepped is None:
                    continue
                stepped_any = True
                previous_run_id, flag = stepped
                tier: JudgedEvidenceTier | None = None
                if graded_by == "judge":
                    dimension = _is_rubric_dimension(history, self.host)
                    if history.metric not in _JUDGED_MEASURES and not dimension:
                        # A host measure a judge grades names no rubric dimension a judge can be looked up by, so no
                        # rating can ever calibrate it: said so, and never as a calibration gap.
                        unchecked.append(
                            UncheckedMeasure(
                                measure=measure,
                                run_id=run_id,
                                variant_key=series.variant_key,
                                reason="a judge grades it, but it names no rubric dimension whose judges can be looked "
                                "up, so it can never be checked; watch the rubric dimension it is read from instead",
                            )
                        )
                        continue
                    if judged_refusal is not None:
                        unchecked.append(
                            UncheckedMeasure(
                                measure=measure, run_id=run_id, variant_key=series.variant_key, reason=judged_refusal
                            )
                        )
                        continue
                    if results is None:
                        # The read the history made: the whole scope when it fit the budget, else the subject's runs
                        # alone, which the history found within it. A step read over named runs read no scope, so its
                        # judges are tiered as a history of the subject would have read them.
                        if step is None:
                            narrowed = history.narrowed_read_disclosure
                        elif subject_id is not None and not self._scope_fits(scope_id):
                            narrowed = "the subject's runs alone"
                        try:
                            results = self._judged_results(scope_id, subject_id, narrowed=narrowed)
                        except ValidationFailedError as refused:
                            # The judges' tiers are past the read budget: this judged measure is not checked, and the
                            # code-graded measures beside it still are.
                            judged_refusal = f"its judges' tiers could not be read: {refused.message}"
                            log.error(
                                "eval.regression judged tiers refused run=%s measure=%s: %s",
                                run_id,
                                measure,
                                refused.message,
                            )
                            unchecked.append(
                                UncheckedMeasure(
                                    measure=measure,
                                    run_id=run_id,
                                    variant_key=series.variant_key,
                                    reason=judged_refusal,
                                )
                            )
                            continue
                    if tiers is None:
                        tiers = judge_evidence_tiers(
                            judge_agreement(self.host.storage.query_calibration_ratings(scope_id), results),
                            judge_self_agreement(results),
                            _step_judges(METRIC_COMPOSITE, results),
                        )
                    step_results = [
                        result
                        for result in results
                        if result.eval_run_id in (previous_run_id, run_id) and result.variant_key == series.variant_key
                    ]
                    judges = _step_judges(history.metric, step_results, dimension=dimension)
                    tier = tier_for_judges(tiers, judges) if judges else "undetermined"
                    if tier != "calibrated":
                        log.info(
                            "eval.regression withheld run=%s measure=%s variant=%s: its judges stand on %s, not "
                            "calibrated",
                            run_id,
                            history.metric,
                            series.variant_key,
                            tier,
                        )
                        unchecked.append(
                            UncheckedMeasure(
                                measure=measure,
                                run_id=run_id,
                                variant_key=series.variant_key,
                                reason=f"its judges stand on {tier}, not calibrated, so no alert on it is delivered; "
                                "a person's ratings of its scores calibrate them (judge_profiles_list shows each "
                                "judge's tier)",
                            )
                        )
                        continue
                if flag is None:
                    continue
                alerts.append(
                    RegressionAlert(
                        scope_id=scope_id,
                        run_id=run_id,
                        previous_run_id=previous_run_id,
                        subject_id=series.subject_id,
                        subject_label=series.subject_label,
                        variant_key=series.variant_key,
                        variant_identity_version=series.variant_identity_version,
                        model=series.model,
                        measure=history.metric,
                        regression=flag,
                        graded_by=graded_by,
                        evidence_tier=tier,
                        narrowed_read_disclosure=(
                            narrowed_read_disclosure(subject_id, budget=read_tier.READING_BUDGET, tiers=True)
                            if graded_by == "judge"
                            and (history.narrowed_read_disclosure if step is None else narrowed)
                            and subject_id is not None
                            else None
                        ),
                    )
                )
            # A step read over named runs always has a run to compare with, so a measure with no valued step into the
            # run there was not compared; on the subject's whole history a contestant's first run has no step, and only
            # a withheld latency is said.
            if not stepped_any and (step is not None or history.contended_latency_disclosure is not None):
                unchecked.append(
                    UncheckedMeasure(
                        measure=measure,
                        run_id=run_id,
                        reason=f"{history.contended_latency_disclosure} So no step into this run was compared; "
                        "declare measure_latency on the launch for latency to be read serially"
                        if history.contended_latency_disclosure is not None
                        else "no step into this run was compared: it, or the run it is compared with, carries no "
                        "value of it",
                    )
                )
        return WatchReading(alerts=alerts, unchecked=unchecked)

    def _judged_dimensions(self) -> frozenset[str] | None:
        """The rubric dimensions and dual axes the watched judged measures are read off, or None where one of them,
        the composite, is read off every dimension a result was scored on."""
        dimensions: set[str] = set()
        for measure in self.measures:
            metric = resolve_measure_name(measure)
            if metric == METRIC_COMPOSITE:
                return None
            if metric in _JUDGED_MEASURES or (
                metric not in _HISTORY_MEASURES and self.host.profile.measures.get(metric) is None
            ):
                dimensions.add(metric)
        return frozenset(dimensions)

    def _step_read(self, run_id: str, scope_id: str, against: Sequence[str]) -> _StepRead:
        """The completed runs a named step is read over, ``against`` and ``run_id``, and their results' readings."""
        run_ids = [*dict.fromkeys([*against, run_id])]
        runs = [run for run in self.host.storage.load_eval_runs(run_ids, scope_id) if run.status == "completed"]
        results: list[ResultView] = list(self.host.storage.iter_result_readings([run.id for run in runs], scope_id))
        return _StepRead(runs=runs, results=results)

    def _step_history(self, step: _StepRead, measure: str, subject_id: str | None) -> HistoryResult:
        """One measure seriesed over a named step's runs alone, as the history lens series a scope's.

        :raises ValidationFailedError: The measure cannot be seriesed.
        """
        try:
            return compute_history(
                list(step.runs),
                step.results,
                metric=measure,
                min_absolute_change=self.min_absolute_change,
                min_relative_change=self.min_relative_change,
                subject_id=subject_id,
                known_run_ids={run.id for run in step.runs},
                archived_run_ids=set(),
                profile=self.host.profile,
                rubric_dimensions=self.rubric_dimensions,
            )
        except HistoryError as refused:
            raise ValidationFailedError(refused.fault, remedy=refused.remedy) from refused

    def _scope_fits(self, scope_id: str) -> bool:
        """Whether the scope's runs promise no more results than the read tier's budget: the test a history makes
        before it reads the scope whole."""
        runs = list_runs(self.host, scope_id, include_archived=True)
        return sum(read_tier.results_estimate(run) for run in runs) <= read_tier.READING_BUDGET

    def _judged_results(self, scope_id: str, subject_id: str | None, *, narrowed: str | None) -> list[ResultView]:
        """The results a judged step's tiers are read over: the scope's, or, when the history read one subject's runs
        alone (``narrowed`` is its disclosure), that subject's runs' results, every status and archived ones too.

        Where every judged measure watched is read off a rubric dimension or a dual axis, the runs never judged on one
        of them are left out: no result of theirs names a judge of those dimensions, so none can move a tier the watch
        reads. Every other run is read whole, the step's or not, since a rating or a judge repeat on an earlier run is
        evidence about the same judge.
        """
        # Read as readings (``iter_result_readings``): no judged tier reads a result's verbatim fields or its judge's
        # prose, which a reading leaves out.
        dimensions = self._judged_dimensions()
        if narrowed is None or subject_id is None:
            # The scope the history read whole: its listing's estimate and what its read returned were both within
            # the read tier's budget, or the history would have read the subject's runs instead (below) or refused.
            run_ids: list[str] | None = None
            if dimensions is not None:
                listed = list_runs(self.host, scope_id, include_archived=True)
                judged = [run.id for run in listed if _may_be_judged_on(run, dimensions)]
                run_ids = judged if len(judged) < len(listed) else None
            # In the store's order across runs, as a read of the whole scope is: which of two identical outputs a
            # rating is paired through follows that order.
            scope: list[ResultView] = list(
                self.host.storage.iter_result_readings(run_ids, scope_id, in_store_order=run_ids is not None)
            )
            return scope
        runs = list_runs(self.host, scope_id, include_archived=True)
        subject_runs = [
            run
            for run in runs
            if run.subject_snapshot.subject_id == subject_id
            and (dimensions is None or _may_be_judged_on(run, dimensions))
        ]
        # Among the subject's runs the history read: held to the budget here too, off the listing above and before any
        # result is read, so the tiers are bounded by their own read and never by the history's alone. Read run by run,
        # in the listing's order, as the history read them.
        budget = read_tier.READING_BUDGET
        hold_to_read_budget(_JUDGED_TIERS, scope_id, subject_runs, budget=budget, how=_NARROW_THE_JUDGED_TIERS)
        results: list[ResultView] = list(
            self.host.storage.iter_result_readings([run.id for run in subject_runs], scope_id)
        )
        hold_to_read_budget(
            _JUDGED_TIERS, scope_id, subject_runs, budget=budget, how=_NARROW_THE_JUDGED_TIERS, returned=len(results)
        )
        return results


@dataclass(frozen=True)
class _StepRead:
    """The runs a named step is read over, completed ones alone, and their results' readings."""

    runs: Sequence[EvalRun]
    results: Sequence[ResultView]


def _may_be_judged_on(run: EvalRun, dimensions: frozenset[str]) -> bool:
    """Whether a result of ``run`` can hold a judge's score on one of ``dimensions``.

    A run records which judge scores each dimension it is judged on, and nothing scores one it did not record; a run
    that recorded no attribution cannot say, so it is read.
    """
    if run.effective_judges is None:
        return True
    return not dimensions.isdisjoint({*run.effective_judges, *run.rubric_scales})


#: The read a judged step's evidence tiers are refused as past the read budget.
_JUDGED_TIERS = "regression_watch_judged_tiers"

#: How that read narrows: nothing narrower than the run's subject exists for a watch.
_NARROW_THE_JUDGED_TIERS = (
    "nothing narrower than the run's own subject exists for a regression watch (it reads every run of that subject, "
    "archived ones too), so a subject this large is not checked"
)


def _step_into(series: MeasureSeries, run_id: str) -> tuple[str, RegressionFlag | None] | None:
    """The preceding run on the step into the point ``run_id`` holds in ``series``, and the step's flag where it reads
    regressed (None where it does not); None where the series holds no step into it: the run's point is the first, or
    it or the one before carries no value (a latency withheld as read under concurrency leaves a point with none)."""
    for index, point in enumerate(series.points):
        if point.run_id != run_id:
            continue
        if index == 0 or point.value is None or series.points[index - 1].value is None:
            return None
        regressed = point.regression is not None and point.regression.label == "regressed"
        return series.points[index - 1].run_id, point.regression if regressed else None
    return None


__all__ = ["RegressionAlert", "RegressionSink", "RegressionWatch", "UncheckedMeasure", "WatchReading"]
