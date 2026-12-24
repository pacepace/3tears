"""What a unit dimension's judge reads of one unit, and the readings its judgements give (#1552).

The judge reads one unit's segments, each under its host's tags, against the cell's own case material. A cell reads the
share of its scored units that pass, with their number; a cell with no unit reads nothing, never 0; a unit whose call
failed loses the cell's reading, counted apart; units the judge could not tell are out of the denominator. The text is
invented: a ferry timetable's answers.
"""

from __future__ import annotations

import pytest

from threetears.evals.kernel.result_condition import JUDGE_CANNOT_TELL_OUTCOME
from threetears.evals.kernel.unit_rubric import (
    UNIT_LOST_OUTCOME,
    cut_units,
    describe_unit_dim_reading,
    projected_unit_dim_readings,
    unit_dim_instruments,
    unit_judge_evidence,
)
from threetears.evals.schema import ClaimEvidence, JudgeEvidence, Segment, UnitDimScores, UnitScore
from threetears.evals.schema.models import RubricScore

_DIM = "ferry.answers_the_question"

_CLAIMS = ClaimEvidence(
    segmentation="answers-v1",
    segments=(
        Segment(text="Here are your answers."),
        Segment(text="The first ferry leaves at 06:40.", unit=0, tags={"question": "q1", "pier": "3"}),
        Segment(text="It runs daily.", unit=0),
        Segment(text="The last ferry leaves at 22:10.", unit=1, tags={"question": "q2"}),
    ),
)

_EVIDENCE = JudgeEvidence(subject="a timetable desk", case_material="the summer timetable", artifact="the whole reply")


def _readings(scores: UnitDimScores) -> dict[str, float]:
    """The readings a cell carries under the dimension: its projected rows that hold a value."""
    return {name: value for name, value, _ in projected_unit_dim_readings(_DIM, scores) if value is not None}


def _unit(
    unit: int, *, score: int | None = None, cannot_tell: str | None = None, error: str | None = None
) -> UnitScore:
    judged = None if score is None else RubricScore(dim=_DIM, scale="pass_fail", axis="capability", score=score)
    return UnitScore(unit=unit, score=judged, cannot_tell=cannot_tell, error=error)


def _scores(*units: UnitScore) -> UnitDimScores:
    return UnitDimScores(segmentation="answers-v1", judge_config_id="builtin:abc", units=units)


def test_a_unit_of_control_characters_alone_is_still_read() -> None:
    """Flips if a unit's text is trimmed again by another rule than its segment's was: Python's drops separators a
    segment keeps, which left an empty artifact and failed the whole cell."""
    cut = _CLAIMS.model_copy(update={"segments": (Segment(unit=0, text="\x1f"),)})

    assert unit_judge_evidence(_EVIDENCE, cut, 0).artifact == "\x1f"


def test_the_judge_reads_one_units_segments_under_their_tags_against_the_cells_case_material() -> None:
    first = unit_judge_evidence(_EVIDENCE, _CLAIMS, 0)

    assert first.artifact == "[question=q1, pier=3]\nThe first ferry leaves at 06:40.\n\nIt runs daily."
    assert (first.subject, first.case_material) == (_EVIDENCE.subject, _EVIDENCE.case_material)
    assert unit_judge_evidence(_EVIDENCE, _CLAIMS, 1).artifact == "[question=q2]\nThe last ferry leaves at 22:10."
    assert cut_units(_CLAIMS) == (0, 1), "the preamble is no unit"
    with pytest.raises(ValueError, match="holds no segment of unit 2"):
        unit_judge_evidence(_EVIDENCE, _CLAIMS, 2)


def test_a_cell_reads_the_share_of_its_units_that_pass_with_their_number() -> None:
    scores = _scores(_unit(0, score=1), _unit(1, score=0), _unit(2, score=1), _unit(3, score=1))

    assert _readings(scores) == {_DIM: 0.75, f"{_DIM}_units": 4.0}
    assert projected_unit_dim_readings(_DIM, scores) == [(_DIM, 0.75, None), (f"{_DIM}_units", 4.0, None)]


def test_a_cell_with_no_unit_carries_no_reading_never_zero() -> None:
    assert _readings(_scores()) == {}
    assert projected_unit_dim_readings(_DIM, _scores()) == [], "no row at all, so no mean counts it"


def test_a_unit_the_judge_could_not_tell_is_out_of_the_denominator() -> None:
    scores = _scores(_unit(0, score=0), _unit(1, cannot_tell="the answer is cut off"))

    assert _readings(scores) == {_DIM: 0.0, f"{_DIM}_units": 1.0}
    assert projected_unit_dim_readings(_DIM, _scores(_unit(0, cannot_tell="cut off"))) == [
        (_DIM, None, JUDGE_CANNOT_TELL_OUTCOME)
    ]


def test_a_units_failed_call_loses_the_cells_reading_counted_apart() -> None:
    scores = _scores(_unit(0, score=1), _unit(1, error="deadline"))

    assert _readings(scores) == {}
    assert projected_unit_dim_readings(_DIM, scores) == [(_DIM, None, UNIT_LOST_OUTCOME)]


def test_the_rate_ranks_as_a_share_and_its_n_is_a_diagnostic() -> None:
    rate = describe_unit_dim_reading(_DIM, dim=_DIM)
    count = describe_unit_dim_reading(f"{_DIM}_units", dim=_DIM)

    assert (rate.higher_is_better, rate.value_range, rate.transferability_class) == (True, (0.0, 1.0), "judge_mediated")
    assert (count.higher_is_better, count.diagnostic) == (None, True)
    with pytest.raises(ValueError, match="no reading of unit dimension"):
        describe_unit_dim_reading(f"{_DIM}_other", dim=_DIM)


def test_each_unit_reading_is_traced_to_its_dimension() -> None:
    rows = [(_DIM, _DIM), (f"{_DIM}_units", _DIM), ("ferry.tone", None)]

    assert unit_dim_instruments(rows) == {_DIM: _DIM, f"{_DIM}_units": _DIM}
    with pytest.raises(ValueError, match="no reading of unit dimension"):
        unit_dim_instruments([("ferry.tone", _DIM)])
