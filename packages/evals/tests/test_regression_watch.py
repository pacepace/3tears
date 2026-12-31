"""A regression found the moment a run completes, delivered through the host's sink (#647).

Driven through a launching host's job manager — the real terminal transition — over the toy host's store: a
baseline run is stored, a second run's job writes its results and completes, and the watch the
:class:`~threetears.evals.run.launch.LaunchHost` was handed as ``on_run_end`` checks it against the history.
"""

from __future__ import annotations

from dataclasses import replace

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest

from threetears.evals.kernel import default_job_timeout
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.result_reading import ReadingsRead
from threetears.evals.kernel.run_pages import VERBATIM_RESULT_FIELDS
from threetears.evals.schema import RubricScore
from threetears.evals.schema.models import TRANSCRIPT_DIM_ID, EvalResult, EvalRun
from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.metrics import MeasureFamily, MetricDescriptor
from threetears.evals.ops import RegressionAlert, RegressionSink, RegressionWatch, scope_history
from threetears.evals.run.launch import LaunchHost
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_calibration_rating, make_eval_result, make_eval_run
from packages.evals.tests.fixtures.toyhost.host import toyhost_host, with_registry
from packages.evals.tests.fixtures.toyhost.profile import TOYHOST_MEASURES, toyhost_profile
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS
from packages.evals.tests.off_loop import off_loop

_SCOPE = "uni-1"
_CASES = [f"c{i}" for i in range(12)]
_JUDGE = "judge-model"


class _RecordingSink(RegressionSink):
    """Keeps every alert it is handed."""

    def __init__(self) -> None:
        self.alerts: list[RegressionAlert] = []

    async def __call__(self, alert: RegressionAlert) -> None:
        self.alerts.append(alert)


class _BrokenSink(RegressionSink):
    """Raises on every alert, and counts how often it was asked."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, alert: RegressionAlert) -> None:
        self.calls += 1
        raise RuntimeError("the pager is down")


class _RecordsResultReads(InMemoryDocumentStore):
    """Records what each read of results asked the store to leave out."""

    def __init__(self) -> None:
        super().__init__()
        self.excluded: list[frozenset[str]] = []

    def by_doc_type(
        self,
        doc_type: str,
        scope_id: str,
        *,
        order_by: str | None = None,
        descending: bool = True,
        limit: int | None = None,
        exclude: Sequence[str] = (),
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> list[dict[str, Any]]:
        if doc_type == "eval_result":
            self.excluded.append(frozenset(exclude))
        return super().by_doc_type(
            doc_type,
            scope_id,
            order_by=order_by,
            descending=descending,
            limit=limit,
            exclude=exclude,
            field_in=field_in,
            **field_eq,
        )

    def iter_narrowed(
        self,
        doc_type: str,
        scope_id: str,
        *,
        exclude: Sequence[str] = (),
        exclude_in_items: Mapping[str, Sequence[str]] = {},
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> Iterator[dict[str, Any]]:
        # The store's own narrowed read, which a read of readings makes on the store's path.
        if doc_type == "eval_result":
            self.excluded.append(frozenset(exclude))
        return super().iter_narrowed(
            doc_type, scope_id, exclude=exclude, exclude_in_items=exclude_in_items, field_in=field_in, **field_eq
        )


def _results(run: EvalRun, *, cost: float, transcript: int, cost_per_case: float = 0.0001) -> list[EvalResult]:
    return [
        make_eval_result(
            id=f"{run.id}-{case}",
            eval_run_id=run.id,
            scope_id=_SCOPE,
            test_case_id=case,
            cost_usd=cost + index * cost_per_case,
            transcript_score=RubricScore(
                dim=TRANSCRIPT_DIM_ID,
                score=transcript,
                scale="ordinal",
                served_model=_JUDGE,
                axis="capability",
                judge_temperature=0.0,
            ),
        )
        for index, case in enumerate(_CASES)
    ]


def _launch_host(storage: EvalStorage, watch: RegressionWatch) -> LaunchHost:
    eval_host = toyhost_host(storage=storage)
    return LaunchHost(
        eval_host=with_registry(eval_host, {}),
        settings=lambda: TOYHOST_LAUNCH_SETTINGS,
        job_timeout_factory=default_job_timeout,
        world_placements=lambda run: {},
        on_run_end=watch,
    )


async def _drive(
    sink: RegressionSink,
    *,
    measures: Sequence[str],
    calibrate: bool = False,
    declined_cost: float = 0.05,
    store: InMemoryDocumentStore | None = None,
) -> tuple[EvalStorage, EvalRun]:
    """Store a baseline run, then complete a second one through the launching host's job manager."""
    storage = EvalStorage(store if store is not None else InMemoryDocumentStore())
    baseline = make_eval_run(
        id="run-a", scope_id=_SCOPE, test_case_ids=_CASES, status="completed", created_at="2026-10-01T00:00:00Z"
    )
    off_loop(storage.save_eval_run, baseline)
    for result in _results(baseline, cost=0.01, transcript=5):
        off_loop(storage.save_eval_result, result)
    later = make_eval_run(id="run-b", scope_id=_SCOPE, test_case_ids=_CASES, created_at="2026-10-02T00:00:00Z")
    # Each case moves its own amount: one move for every case on an unbounded measure is never called separated.
    declined = _results(later, cost=declined_cost, transcript=1, cost_per_case=0.0003)
    if calibrate:
        # A person rates every result of both runs exactly as the judge scored it: 24 results, perfect agreement.
        for result in [*_results(baseline, cost=0.01, transcript=5), *declined]:
            assert result.transcript_score is not None
            off_loop(
                storage.save_calibration_rating,
                make_calibration_rating(
                    scope_id=_SCOPE,
                    run_id=result.eval_run_id,
                    result_id=result.id,
                    rubric_dim=TRANSCRIPT_DIM_ID,
                    score=result.transcript_score.score,
                ),
            )

    eval_host = toyhost_host(storage=storage)
    watch = RegressionWatch(host=eval_host, sink=sink, measures=measures, min_absolute_change=0.01)
    launch_host = _launch_host(storage, watch)

    async def work(progress: object) -> None:
        for result in declined:
            off_loop(storage.save_eval_result, result)

    job_ids = await launch_host.job_manager.start_group([(later, work, None)])
    await launch_host.job_manager.wait_for(job_ids)
    stored = off_loop(storage.load_eval_run, later.id, _SCOPE)
    assert stored is not None
    return storage, stored


async def test_one_regression_is_delivered_and_an_uncalibrated_judged_one_is_withheld() -> None:
    sink = _RecordingSink()

    _, run = await _drive(sink, measures=("cost_usd", TRANSCRIPT_DIM_ID))

    assert run.status == "completed"
    assert len(sink.alerts) == 1, "cost regressed and was delivered; the transcript fell on an uncalibrated judge"
    alert = sink.alerts[0]
    assert (alert.measure, alert.run_id, alert.previous_run_id) == ("cost_usd", "run-b", "run-a")
    assert alert.regression.label == "regressed"
    assert alert.regression.test and alert.regression.min_absolute_change == 0.01
    assert alert.regression.delta is not None and alert.regression.delta > 0.01
    assert (alert.graded_by, alert.evidence_tier) == ("code", None)


async def test_a_judged_regression_fires_once_its_judge_is_calibrated() -> None:
    sink = _RecordingSink()

    await _drive(sink, measures=(TRANSCRIPT_DIM_ID,), calibrate=True)

    assert [(alert.measure, alert.graded_by, alert.evidence_tier) for alert in sink.alerts] == [
        (TRANSCRIPT_DIM_ID, "judge", "calibrated")
    ]


async def test_the_judged_tiers_read_results_without_their_verbatim_fields() -> None:
    """A judged step's evidence tiers read every result of the run's history, and no tier reads a world's event log or
    a kind's payload, so the store is asked to leave both out."""
    store = _RecordsResultReads()

    await _drive(_RecordingSink(), measures=(TRANSCRIPT_DIM_ID,), calibrate=True, store=store)

    assert any(frozenset(VERBATIM_RESULT_FIELDS) <= excluded for excluded in store.excluded), store.excluded


async def test_a_measure_that_did_not_move_past_the_threshold_delivers_nothing() -> None:
    sink = _RecordingSink()

    await _drive(sink, measures=("cost_usd",), declined_cost=0.012)

    assert sink.alerts == []


async def test_a_failing_sink_neither_changes_the_run_nor_stops_the_next_alert() -> None:
    sink = _BrokenSink()

    _, run = await _drive(sink, measures=("cost_usd", "total_ms", "cost_usd"))

    assert run.status == "completed"
    assert sink.calls == 2, "each cost alert was offered, the first failure notwithstanding"


def test_a_watch_refuses_a_measure_the_history_cannot_series_and_an_empty_one() -> None:
    host = toyhost_host()
    with pytest.raises(ValueError, match="cannot track 'score'"):
        RegressionWatch(host=host, sink=_RecordingSink(), measures=("score",))
    with pytest.raises(ValueError, match="at least one measure"):
        RegressionWatch(host=host, sink=_RecordingSink(), measures=())


_GREETING, _CHARACTER = "dj.greeting", "dj.character"


def _two_dimension_scope(*, calibrated: tuple[str, ...]) -> EvalStorage:
    """Two completed runs scored on two rubric dimensions, both falling from about 4.5 to about 1.5 case by case, with
    a person's ratings agreeing with the judge on every result of ``calibrated`` dimensions alone (24 results each)."""
    storage = EvalStorage(InMemoryDocumentStore())
    for order, (run_id, high) in enumerate((("run-a", True), ("run-b", False))):
        run = make_eval_run(
            id=run_id,
            scope_id=_SCOPE,
            test_case_ids=_CASES,
            status="completed",
            created_at=f"2026-10-0{order + 1}T00:00:00Z",
        )
        off_loop(storage.save_eval_run, run)
        for index, case in enumerate(_CASES):
            # Each case its own amount: highs alternate 5 and 4, lows 1 and 2 on a different period.
            score = (5 if index % 2 else 4) if high else (1 if index % 3 else 2)
            result = make_eval_result(
                id=f"{run_id}-{case}",
                eval_run_id=run_id,
                scope_id=_SCOPE,
                test_case_id=case,
                rubric_scores=[
                    RubricScore(
                        dim=dimension,
                        score=score,
                        scale="ordinal",
                        served_model=_JUDGE,
                        axis="capability",
                        judge_temperature=0.0,
                    )
                    for dimension in (_GREETING, _CHARACTER)
                ],
            )
            off_loop(storage.save_eval_result, result)
            for dimension in calibrated:
                off_loop(
                    storage.save_calibration_rating,
                    make_calibration_rating(
                        scope_id=_SCOPE, run_id=run_id, result_id=result.id, rubric_dim=dimension, score=score
                    ),
                )
    return storage


class _RecordsReadingReads(EvalStorage):
    """Records the runs each read of result readings named, or None for a read of the whole scope."""

    def __init__(self) -> None:
        super().__init__(InMemoryDocumentStore())
        self.read_runs: list[list[str] | None] = []

    def iter_result_readings(
        self, run_ids: Sequence[str] | None, scope_id: str, /, *, in_store_order: bool = False
    ) -> ReadingsRead:
        self.read_runs.append(None if run_ids is None else list(run_ids))
        return super().iter_result_readings(run_ids, scope_id, in_store_order=in_store_order)


def test_a_dimension_s_tiers_skip_runs_never_judged_on_it_and_keep_earlier_rated_ones() -> None:
    """The ratings that calibrate the judge sit on two runs before the step, so a read of the step's runs alone would
    withhold the alert; a run judged on another dimension can name no judge of this one, so it is not read."""
    storage = _RecordsReadingReads()
    history = (("old-1", True, True), ("old-2", True, True), ("run-a", True, False), ("run-b", False, False))
    for order, (run_id, high, rated) in enumerate((*history, ("other", True, True))):
        dimension = _CHARACTER if run_id == "other" else _GREETING
        run = make_eval_run(
            id=run_id,
            scope_id=_SCOPE,
            test_case_ids=_CASES,
            status="completed",
            created_at=f"2026-10-0{order + 1}T00:00:00Z",
            judge_model=_JUDGE,
            effective_judges={dimension: _JUDGE},
            rubric_scales={dimension: "ordinal"},
        )
        off_loop(storage.save_eval_run, run)
        for index, case in enumerate(_CASES):
            score = (5 if index % 2 else 4) if high else (1 if index % 3 else 2)
            result = make_eval_result(
                id=f"{run_id}-{case}",
                eval_run_id=run_id,
                scope_id=_SCOPE,
                test_case_id=case,
                rubric_scores=[
                    RubricScore(
                        dim=dimension,
                        score=score,
                        scale="ordinal",
                        served_model=_JUDGE,
                        axis="capability",
                        judge_temperature=0.0,
                    )
                ],
            )
            off_loop(storage.save_eval_result, result)
            if rated:
                off_loop(
                    storage.save_calibration_rating,
                    make_calibration_rating(
                        scope_id=_SCOPE, run_id=run_id, result_id=result.id, rubric_dim=dimension, score=score
                    ),
                )
    watch = RegressionWatch(
        host=toyhost_host(storage=storage),
        sink=_RecordingSink(),
        measures=(_GREETING,),
        rubric_dimensions={_GREETING: "ordinal", _CHARACTER: "ordinal"},
    )

    reading = off_loop(watch.read, "run-b", _SCOPE)

    assert [(alert.measure, alert.evidence_tier) for alert in reading.alerts] == [(_GREETING, "calibrated")]
    tier_read = storage.read_runs[-1]
    assert tier_read is not None and set(tier_read) == {"old-1", "old-2", "run-a", "run-b"}


def test_a_rubric_dimension_is_seriesed_by_its_name_from_its_counted_scores() -> None:
    storage = _two_dimension_scope(calibrated=())

    history = scope_history(toyhost_host(storage=storage), _SCOPE, metric=_GREETING)

    (series,) = history.series
    assert [point.run_id for point in series.points] == ["run-a", "run-b"]
    assert [point.value for point in series.points] == [4.5, pytest.approx(4 / 3)]
    assert series.points[1].regression is not None and series.points[1].regression.label == "regressed"


def test_a_name_no_result_was_scored_on_is_refused_not_seriesed_empty() -> None:
    storage = _two_dimension_scope(calibrated=())

    with pytest.raises(ValidationFailedError, match="unknown history metric 'dj.greetnig'") as refused:
        scope_history(toyhost_host(storage=storage), _SCOPE, metric="dj.greetnig")
    assert "rubric dimension" in (refused.value.remedy or "")


def test_a_dimension_s_alert_is_tiered_by_its_own_judges_alone() -> None:
    """Greeting's judge is calibrated and character's is not: greeting alerts, and character's uncalibrated judge
    neither blocks it nor is alerted on. The composite rests on both, so it is withheld."""
    storage = _two_dimension_scope(calibrated=(_GREETING,))
    watch = RegressionWatch(
        host=toyhost_host(storage=storage),
        sink=_RecordingSink(),
        measures=(_GREETING, _CHARACTER, "composite"),
        min_absolute_change=0.01,
        rubric_dimensions={_GREETING: "ordinal", _CHARACTER: "ordinal"},
    )

    reading = watch.read("run-b", _SCOPE)

    assert [(alert.measure, alert.graded_by, alert.evidence_tier) for alert in reading.alerts] == [
        (_GREETING, "judge", "calibrated")
    ]
    assert [(item.measure, "not calibrated" in item.reason) for item in reading.unchecked] == [
        (_CHARACTER, True),
        ("composite", True),
    ]


def test_a_watch_admits_a_dimension_its_template_declares_before_any_run_is_scored_on_it() -> None:
    storage = EvalStorage(InMemoryDocumentStore())
    host = toyhost_host(storage=storage)

    RegressionWatch(host=host, sink=_RecordingSink(), measures=(_GREETING,), rubric_dimensions={_GREETING: "ordinal"})
    with pytest.raises(ValueError, match="dj.greeting"):
        RegressionWatch(host=host, sink=_RecordingSink(), measures=(_GREETING,))


_JUDGED_FAMILY = MeasureFamily(name="reviewer_judged", graded_by="judge", description="A judge's reading.")


def _judge_graded_host_measure() -> MetricDescriptor:
    """A host measure a judge grades: numeric, higher better, in a family the host declares judge-graded."""
    return MetricDescriptor.model_validate(
        {
            "name": "tidiness",
            "reader_name": "Tidiness",
            "data_type": "numeric",
            "family": _JUDGED_FAMILY.name,
            "transferability_class": "judge_mediated",
            "attribution_scope": "subsystem",
            "description": "How tidy a judge reads the output.",
            "higher_is_better": True,
        }
    )


def test_a_judge_graded_host_measure_is_reported_as_never_checkable_not_as_uncalibrated() -> None:
    """It names no rubric dimension a judge can be looked up by, so no rating could ever calibrate it: the report says
    so, rather than sending an operator to rate it."""
    storage = EvalStorage(InMemoryDocumentStore())
    for order, run_id in enumerate(("run-a", "run-b")):
        off_loop(
            storage.save_eval_run,
            make_eval_run(
                id=run_id,
                scope_id=_SCOPE,
                test_case_ids=_CASES,
                status="completed",
                created_at=f"2026-10-0{order + 1}T00:00:00Z",
            ),
        )
        for index, case in enumerate(_CASES):
            off_loop(
                storage.save_eval_result,
                make_eval_result(
                    id=f"{run_id}-{case}",
                    eval_run_id=run_id,
                    scope_id=_SCOPE,
                    test_case_id=case,
                    host_measures={"tidiness": (0.9 if order == 0 else 0.3) + 0.01 * (index % (3 + order))},
                ),
            )
    profile = toyhost_profile()
    measures = MeasureRegistry(
        (*TOYHOST_MEASURES, _judge_graded_host_measure()),
        families=(*profile.measures.families, _JUDGED_FAMILY),
    )
    host = toyhost_host(storage=storage, profile=replace(profile, measures=measures))
    watch = RegressionWatch(host=host, sink=_RecordingSink(), measures=("tidiness",), min_absolute_change=0.01)

    reading = watch.read("run-b", _SCOPE)

    assert reading.alerts == []
    (unchecked,) = reading.unchecked
    assert unchecked.measure == "tidiness"
    assert "can never be checked" in unchecked.reason and "calibrat" not in unchecked.reason
