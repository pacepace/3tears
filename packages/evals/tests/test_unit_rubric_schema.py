"""A template's unit-scoped rubric dimensions, and what their judge leaves on a result (#1552).

A unit dimension is a plain rubric dimension declared on ``EvalTemplate.unit_rubric``: pass/fail, since it reads as the
share of a cell's units that pass, and named apart from every other judged name the template's readings take. A
result stores one ``UnitScore`` per unit of its cut, each holding exactly one of a score, a can't-tell and an error.
The text is invented: a ferry timetable's answers.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from packages.evals.tests.factories import make_eval_result
from threetears.evals.schema import UnitDimScores, UnitScore
from threetears.evals.schema.models import (
    ClaimCriterion,
    EvalTemplate,
    PageBudget,
    RepairBudget,
    RubricDim,
    RubricScore,
)

_DIM = "ferry.answers_the_question"


def _dim(name: str = _DIM, scale: Any = "pass_fail") -> RubricDim:
    return RubricDim(name=name, description="the answer says when the ferry leaves", scale=scale, judge="builtin")


def _template(**fields: Any) -> EvalTemplate:
    return EvalTemplate(
        scope_id="u", name="ferry answers", intent="answer timetable questions", candidate_kind="k", **fields
    )


def _score(dim: str = _DIM, score: int = 1) -> RubricScore:
    return RubricScore(dim=dim, scale="pass_fail", axis="capability", score=score)


def test_a_template_declares_a_unit_dimension_and_stores_nothing_new_without_one() -> None:
    template = _template(unit_rubric=[_dim()])

    assert [dim.name for dim in template.unit_rubric] == [_DIM]
    assert "unit_rubric" not in _template().model_dump(mode="json"), "left out while empty, so stored as before"


def test_an_ordinal_unit_dimension_is_refused_since_its_rate_is_a_share_that_passes() -> None:
    with pytest.raises(ValidationError, match="is ordinal; a unit dimension reads as the share"):
        _template(unit_rubric=[_dim(scale="ordinal")])


@pytest.mark.parametrize(
    ("fields", "holder"),
    [
        ({"rubric": [_dim()]}, "rubric dimension 'ferry.answers_the_question'"),
        ({"rubric": [_dim(f"{_DIM}_units")]}, "rubric dimension 'ferry.answers_the_question_units'"),
        ({"unit_rubric": [_dim(), _dim()]}, "unit dimension 'ferry.answers_the_question'"),
    ],
)
def test_a_name_a_unit_dimensions_readings_take_is_taken_by_nothing_else(fields: dict[str, Any], holder: str) -> None:
    unit_rubric = fields.pop("unit_rubric", [_dim()])

    with pytest.raises(ValidationError, match=f"which {holder} already takes"):
        _template(unit_rubric=unit_rubric, **fields)


def test_a_claim_criterion_owns_the_names_its_readings_take_against_a_unit_dimension() -> None:
    criterion = ClaimCriterion(
        name="ferry.answers",
        pages=PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
        repairs=RepairBudget(rounds=2, max_items_per_cell=4),
        judge="builtin",
    )

    with pytest.raises(ValidationError, match="claim criterion 'ferry.answers' already takes"):
        _template(claim_criteria=[criterion], unit_rubric=[_dim("ferry.answers_the_question")])


def test_a_unit_holds_exactly_one_of_a_score_a_cant_tell_and_an_error() -> None:
    UnitScore(unit=0, score=_score())
    UnitScore(unit=0, cannot_tell="the answer is cut off")
    UnitScore(unit=0, error="deadline")
    with pytest.raises(ValidationError, match="holds exactly one"):
        UnitScore(unit=0, score=_score(), error="deadline")
    with pytest.raises(ValidationError, match="holds nothing"):
        UnitScore(unit=0)


def test_units_are_numbered_in_order_once_each() -> None:
    with pytest.raises(ValidationError, match="numbered 0..n-1 in order"):
        UnitDimScores(
            segmentation="answers-v1",
            judge_config_id="builtin:abc",
            units=(UnitScore(unit=1, score=_score()), UnitScore(unit=0, score=_score())),
        )


def test_a_result_refuses_a_unit_score_given_on_another_dimension() -> None:
    scores = UnitDimScores(
        segmentation="answers-v1",
        judge_config_id="builtin:abc",
        units=(UnitScore(unit=0, score=_score("ferry.other")),),
    )

    with pytest.raises(ValidationError, match="holds scores given on 'ferry.other'"):
        make_eval_result(unit_scores={_DIM: scores})


def test_a_result_with_no_unit_dimension_is_stored_as_before() -> None:
    assert "unit_scores" not in make_eval_result().model_dump(mode="json")
