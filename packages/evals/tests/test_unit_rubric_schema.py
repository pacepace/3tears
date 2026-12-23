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

from packages.evals.tests.factories import make_eval_result, make_eval_trace, memory_storage
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND
from threetears.evals.kernel.claims.grading import claim_evidence_digest, claim_payload_bytes
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.run import create_template
from threetears.evals.schema import Segment, UnitDimScores, UnitScore
from threetears.evals.schema import models as models_module
from threetears.evals.schema.models import (
    ClaimCriterion,
    ClaimEvidence,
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


def test_a_boundary_unit_dimension_is_refused_where_a_template_is_admitted_never_read_as_a_gain() -> None:
    """A unit dimension's rate ranks as a capability; a boundary one is refused at the model and so at every
    admission, which builds the template through it, here a host's create."""
    boundary = _dim().model_copy(update={"axis": "boundary"})
    with pytest.raises(
        ValidationError, match="is a boundary dimension; a unit dimension's rate is read as a capability"
    ):
        _template(unit_rubric=[boundary])

    host = toyhost_host(storage=memory_storage()[0])
    definition = {
        "name": "ferry answers",
        "intent": "answer timetable questions",
        "candidate_kind": TOY_EXTRACTOR_KIND,
        "unit_rubric": [boundary.model_dump(mode="json")],
    }
    with pytest.raises(ValidationFailedError, match="boundary unit dimension is not supported yet"):
        create_template(host, definition, scope_id=TOYHOST_SCOPE)
    assert host.storage.query_templates(TOYHOST_SCOPE) == []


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


_CUT = ClaimEvidence(segmentation="answers-v1", segments=(Segment(text="The first ferry leaves at 06:40.", unit=0),))
_MATERIAL = "Research: the 06:40 is the first of three."


def test_evidence_with_no_unit_material_is_stored_digested_and_measured_as_before() -> None:
    before = {
        "segmentation": "answers-v1",
        "segments": [{"text": "The first ferry leaves at 06:40.", "unit": 0, "tags": {}}],
        "documents": None,
        "session": None,
    }

    assert _CUT.model_dump(mode="json") == before and _CUT.provenance_free() == before
    assert _CUT.measured() == {**before, "maps_dropped": True}


def test_the_unit_material_moves_no_claims_digest_and_counts_towards_the_traces_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No claims call reads it, so a grade's evidence digest holds without it; the trace stores it, so the cap counts it."""
    evidence = _CUT.model_copy(update={"unit_material": _MATERIAL})

    assert claim_evidence_digest(evidence) == claim_evidence_digest(_CUT)
    grown = claim_payload_bytes(evidence, {}) - claim_payload_bytes(_CUT, {})
    assert grown == len(f',"unit_material":"{_MATERIAL}"'.encode())

    monkeypatch.setattr(models_module, "CLAIM_TRACE_BYTES", claim_payload_bytes(_CUT, {}))
    make_eval_trace(trace=[], claim_evidence=_CUT)
    with pytest.raises(ValidationError, match="CLAIM_TRACE_BYTES allows"):
        make_eval_trace(trace=[], claim_evidence=evidence)


def test_the_unit_material_is_kept_as_written_and_a_blank_one_is_refused() -> None:
    written = f"  {_MATERIAL}\n"

    assert ClaimEvidence(segmentation="a", segments=(), unit_material=written).unit_material == written
    with pytest.raises(ValidationError, match="a cell's unit material is blank"):
        ClaimEvidence(segmentation="a", segments=(), unit_material=" \n")
