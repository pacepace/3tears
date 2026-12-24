"""A run's summary and a trial's grades read what a unit dimension's judge left on each unit (#1566).

The summary states each unit dimension's rate as the report's rows read it (the mean of the results' shares of units
passing), with how many results and units it was read over, and counts apart the results a unit's failed call lost and
those the judge could tell on no unit of. A trial's grades name the unit each was given on. A run with no unit
dimension reads as before. The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

import pytest

from packages.evals.tests.factories import make_eval_result, make_eval_run, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from threetears.evals.analysis import CaseResult, EvalSummary, summarize_run
from threetears.evals.kernel.host import EvalHost
from threetears.evals.schema import EvalResult, UnitDimScores, UnitScore
from threetears.evals.schema.models import RubricScore

_DIM = "ferry.answers_the_question"
_RUN = "run-ferry"


def _unit(
    unit: int, score: int | None = None, *, cannot_tell: str | None = None, error: str | None = None
) -> UnitScore:
    if score is None:
        return UnitScore(unit=unit, cannot_tell=cannot_tell, error=error)
    said = RubricScore(dim=_DIM, scale="pass_fail", axis="capability", score=score, reasoning=f"read unit {unit}")
    return UnitScore(unit=unit, score=said)


def _result(case: str, *units: UnitScore, **fields: object) -> EvalResult:
    scores = UnitDimScores(segmentation="answers-v1", judge_config_id="builtin:abc", units=units)
    return make_eval_result(
        id=f"res-{case}",
        eval_run_id=_RUN,
        test_case_id=case,
        goal_state_outcomes=[],
        **{"unit_scores": {_DIM: scores}, **fields},
    )


def _host(*results: EvalResult) -> EvalHost:
    storage, _ = memory_storage()
    storage.save_eval_run(
        make_eval_run(id=_RUN, test_case_ids=[result.test_case_id for result in results], status="completed")
    )
    for result in results:
        storage.save_eval_result(result)
    return toyhost_host(storage=storage)


def _summary(*results: EvalResult) -> EvalSummary:
    return summarize_run(_host(*results), _RUN, "uni-1")


def test_the_rate_is_the_mean_of_the_results_shares_over_the_units_they_scored() -> None:
    """One result passing 1 of 1 and one passing 1 of 4 read 62.5%, each result once, never the 2 of 5 units pooled."""
    summary = _summary(
        _result("tc-1", _unit(0, 1)), _result("tc-2", _unit(0, 1), _unit(1, 0), _unit(2, 0), _unit(3, 0))
    )

    (dimension,) = summary.unit_dimensions
    assert (dimension.name, dimension.n, dimension.n_units) == (_DIM, 2, 5)
    assert dimension.rate == pytest.approx(0.625)
    judged, line = summary.dimension_lines
    assert "each unit" not in judged, "a whole-answer dimension's line is as it was"
    assert "each unit of a result scored pass/fail" in line and "(2 results, 5 units)" in line
    assert line in summary.render()
    assert [held.name for held in summary.judged] == ["conversation.tone"], "the rubric is summarised as before"


def test_a_lost_result_and_one_the_judge_could_not_tell_on_are_counted_apart_and_never_averaged() -> None:
    summary = _summary(
        _result("tc-1", _unit(0, 1), _unit(1, cannot_tell="cut off")),
        _result("tc-2", _unit(0, 0), _unit(1, error="deadline")),
        _result("tc-3", _unit(0, cannot_tell="cut off")),
        _result("tc-4"),
    )

    (dimension,) = summary.unit_dimensions
    assert (dimension.n, dimension.n_units, dimension.rate) == (1, 1, 1.0)
    assert (dimension.lost, dimension.cannot_tell) == (1, 1), "a result with no unit is neither"
    line = summary.dimension_lines[-1]
    assert "1 result lost to a unit's failed judge call" in line
    assert "the judge could tell on no unit of 1 result" in line


def test_a_result_excluded_as_a_fault_of_the_rig_is_in_no_count() -> None:
    faulted = _result("tc-2", _unit(0, 0), infra_error="the rig fell over")

    summary = _summary(_result("tc-1", _unit(0, 1)), faulted)

    assert summary.n_excluded == 1, "the control: the result is excluded"
    (dimension,) = summary.unit_dimensions
    assert (dimension.n, dimension.n_units, dimension.rate, dimension.lost) == (1, 1, 1.0, 0)


def test_a_dimension_no_result_carries_a_rate_on_says_so() -> None:
    summary = _summary(_result("tc-1"))

    assert summary.dimension_lines[-1].endswith("no result carries a rate")


def test_a_run_with_no_unit_dimension_prints_as_before() -> None:
    summary = _summary(_result("tc-1", unit_scores={}))

    assert summary.unit_dimensions == [] and len(summary.dimension_lines) == len(summary.judged) == 1
    assert "each unit" not in summary.render()
    assert "unit_dimensions" not in summary.model_dump(mode="json")


def test_a_trials_grades_name_the_unit_each_was_given_on() -> None:
    result = _result("tc-1", _unit(0, 1), _unit(1, cannot_tell="the answer is\ncut off"), _unit(2, error="deadline"))

    read = CaseResult.of(result, case="first", given={}, expected=None, answer="06:40")

    assert [(grade.dimension, grade.unit, grade.score) for grade in read.judged] == [
        ("conversation.tone", None, 4),
        (_DIM, 0, 1),
    ]
    assert (read.units_cannot_tell, read.units_failed) == (
        {_DIM: {1: "the answer is\ncut off"}},
        {_DIM: {2: "deadline"}},
    )
    text = read.render()
    assert f"judged {_DIM} on unit 0: 1 — read unit 0" in text
    assert f"judged {_DIM} on unit 1: could not tell — the answer is cut off" in text
    assert f"judged {_DIM} on unit 2: no answer — deadline" in text
    assert CaseResult.model_validate_json(read.model_dump_json()) == read


def test_a_failed_unit_is_no_miss_since_no_pass_reads_a_unit_dimension() -> None:
    read = CaseResult.of(_result("tc-1", _unit(0, 0)), case="first", given={}, expected=None, answer="06:40")

    assert not read.missed and read.state == "passed"


def test_a_trial_with_no_unit_dimension_is_served_as_before() -> None:
    read = CaseResult.of(_result("tc-1", unit_scores={}), case="first", given={}, expected=None, answer="06:40")

    assert read.model_dump(mode="json").keys().isdisjoint({"units_cannot_tell", "units_failed"})
    assert all("unit" not in grade for grade in read.model_dump(mode="json")["judged"])
