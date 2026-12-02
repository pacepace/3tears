"""A regression found the moment a run completes, delivered through the host's sink (#647).

Driven through a launching host's job manager — the real terminal transition — over the toy host's store: a
baseline run is stored, a second run's job writes its results and completes, and the watch the
:class:`~threetears.evals.run.launch.LaunchHost` was handed as ``on_run_end`` checks it against the history.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import pytest

from threetears.evals.kernel import default_job_timeout
from threetears.evals.kernel import EvalStorage
from threetears.evals.kernel.run_pages import VERBATIM_RESULT_FIELDS
from threetears.evals.schema import RubricScore
from threetears.evals.schema.models import TRANSCRIPT_DIM_ID, EvalResult, EvalRun
from threetears.evals.ops import RegressionAlert, RegressionSink, RegressionWatch
from threetears.evals.run.launch import LaunchHost
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_calibration_rating, make_eval_result, make_eval_run
from packages.evals.tests.fixtures.toyhost.host import toyhost_host, with_registry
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
