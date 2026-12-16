"""A unit-scoped rubric dimension: what its judge is shown of one unit, and the readings its judgements give (#1552).

A template's unit dimension (``EvalTemplate.unit_rubric``) is a pass/fail rubric dimension asked once per unit of the
cut the kind renders as its claim evidence (``ClaimEvidence.segments``, each segment's ``unit``), the cut the claim
criteria count their per-unit readings by. Defining the units stays the host's: the engine reads the unit indices and
the tags a host put on each segment, and gives neither a meaning.

**What the judge reads** (:func:`unit_judge_evidence`): the cell's own judge evidence with its artifact replaced by the
unit's segments, in order, each under its tags, and its case material followed by the host's unit material where the
cell has one (``ClaimEvidence.unit_material``: one text for the whole cell, the same in every unit's call). It is an ordinary :class:`~threetears.evals.schema.JudgeEvidence`, and
the call is the dimension's ordinary rubric call over it, worded as a document: so the criterion, the judge config id
and the label key are a rubric dimension's, and an authored judge case over the same evidence asks the same call.

**Its readings** are computed on read from the stored :class:`~threetears.evals.schema.UnitDimScores`, never stored
(:func:`projected_unit_dim_readings`):

- ``<dim>``: the share of the units the judge scored that pass. Ranked, higher is better; a share on 0 to 1, compared
  on the t-path over per-case means, as a claim criterion's per-unit shares are.
- ``<dim>_units``: how many units the judge scored, the rate's n. A diagnostic.

A cell whose cut holds no unit carries neither, never a 0. A unit the judge could not tell is out of the denominator; a
cell all of whose units it could not tell is a can't-tell. A unit whose call failed (it raised, was cut off with its
cell, or was never asked under the cost cap) loses the cell's readings, which an arm counts apart
(:data:`UNIT_LOST_OUTCOME`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Final

from threetears.evals.kernel.metrics import RUBRIC_FAMILY, MetricDescriptor
from threetears.evals.kernel.result_condition import JUDGE_CANNOT_TELL_OUTCOME
from threetears.evals.schema import ClaimEvidence, JudgeEvidence, RubricScore, Segment, UnitDimScores
from threetears.evals.schema.models import UNIT_COUNT_SUFFIX, unit_dim_reading_names

__all__ = [
    "UNIT_LOST_OUTCOME",
    "cut_units",
    "describe_unit_dim_reading",
    "projected_unit_dim_readings",
    "unit_dim_instruments",
    "unit_judge_evidence",
    "unit_score",
]

#: The ``outcome`` a projected row of a unit dimension's rate carries where a unit's call failed: no value, and a loss
#: the arm counts apart, as a claim criterion's lost cell is.
UNIT_LOST_OUTCOME: Final = "unit_lost"


def cut_units(evidence: ClaimEvidence) -> tuple[int, ...]:
    """The units of a cell's cut, in order: each index a segment names, once.

    :param evidence: The cell's claim evidence.
    :return: ``0..n-1``, the evidence's own validation having held them gapless.
    """
    return tuple(sorted({segment.unit for segment in evidence.segments if segment.unit is not None}))


def _render_unit(segments: Sequence[Segment]) -> str:
    """One unit's text as its judge reads it: each of its segments in order, under the host's tags where it has any.

    A segment with tags is headed by them, one ``name=value`` each in the order the host gave them, so the judge reads
    what the host says the segment is (the question it answers, the entry it describes) beside what it says.

    :param segments: The unit's segments, in the order the output holds them.
    :return: The text, segments apart by a blank line.
    :raises ValueError: No segment is given: a unit is at least one segment.
    """
    if not segments:
        raise ValueError("a unit is at least one segment, and none was given")
    return "\n\n".join(
        f"[{', '.join(f'{name}={value}' for name, value in segment.tags.items())}]\n{segment.text}"
        if segment.tags
        else segment.text
        for segment in segments
    )


def unit_judge_evidence(evidence: JudgeEvidence, claims: ClaimEvidence, unit: int) -> JudgeEvidence:
    """What a unit dimension's judge reads of one unit: the cell's subject and case material, and the unit's segments.

    The one place a unit's evidence is made. The returned ``case_material`` is the cell's own, then, where the claim
    evidence carries a unit material, a blank line and that material as the host wrote it, under no heading of the
    engine's. A host authoring a judge case passes the returned ``artifact``, ``case_material`` and ``subject``, so the
    case asks the call a run asks of the unit; leaving one out asks another question.

    Whitespace at the ends of the case material and the subject is dropped, as it is from every judge case a person
    authors and from each segment as it is built: kept, a material ending in a line break would give the unit another label key than the case built from it.

    :param evidence: The judge evidence the kind rendered for the cell, whose subject and case material the unit is
        judged against.
    :param claims: The cell's claim evidence, whose segments the host cut and numbered.
    :param unit: The unit's index.
    :return: The evidence, its artifact the unit rendered (each segment under its tags) and its case material the joined
        text; it names no inputs, since its strings are the input themselves.
    :raises ValueError: The cut holds no segment of ``unit``.
    """
    segments = [segment for segment in claims.segments if segment.unit == unit]
    if not segments:
        raise ValueError(f"the cell's cut ({claims.segmentation!r}) holds no segment of unit {unit}")
    case_material = evidence.case_material
    if claims.unit_material is not None:
        case_material = f"{case_material}\n\n{claims.unit_material}"
    return JudgeEvidence(
        subject=None if evidence.subject is None else evidence.subject.strip(),
        # a blank case material is the kind's to answer for: the run is not failed over it here
        case_material=case_material.strip() or case_material,
        artifact=_render_unit(segments),
    )


def unit_score(scores: Mapping[str, UnitDimScores], dim: str, unit: int) -> RubricScore | None:
    """The judge's score of one unit on one unit dimension, or None where it gave none.

    :param scores: What each unit dimension's judge left on the cell (``EvalResult.unit_scores``).
    :param dim: The dimension.
    :param unit: The unit's index.
    :return: The score; None for a dimension not asked, a unit the cut does not hold, a can't-tell or a failed call.
    """
    held = scores.get(dim)
    return None if held is None else next((each.score for each in held.units if each.unit == unit), None)


def _lost(scores: UnitDimScores) -> bool:
    return any(unit.error is not None for unit in scores.units)


def _unit_dim_readings(dim: str, scores: UnitDimScores) -> dict[str, float]:
    """One cell's readings under one unit dimension, computed from what its judge left on each unit.

    :param dim: The dimension's name, which the rate is read under.
    :param scores: What its judge left on the cell.
    :return: The rate and its n; none for a cell with no unit, one whose every unit the judge could not tell, or one a
        unit's failed call lost.
    """
    if _lost(scores):
        return {}
    scored = [unit.score for unit in scores.units if unit.score is not None]
    if not scored:
        return {}
    rate, count = unit_dim_reading_names(dim)
    return {rate: sum(score.score for score in scored) / len(scored), count: float(len(scored))}


def projected_unit_dim_readings(dim: str, scores: UnitDimScores) -> list[tuple[str, float | None, str | None]]:
    """One cell's rows under one unit dimension, as the score projection emits them: ``(reading, value, outcome)``,
    the outcome None where the row takes the cell's own.

    :param dim: The dimension's name.
    :param scores: What its judge left on the cell.
    :return: The rate and its n where the cell reads them; the rate's null row under :data:`UNIT_LOST_OUTCOME` where a
        unit's call failed, or under the judge's can't-tell where it could tell on no unit; nothing for a cell with no
        unit, which carries no reading.
    """
    if not scores.units:
        return []
    rate, _ = unit_dim_reading_names(dim)
    if _lost(scores):
        return [(rate, None, UNIT_LOST_OUTCOME)]
    readings = _unit_dim_readings(dim, scores)
    if not readings:
        return [(rate, None, JUDGE_CANNOT_TELL_OUTCOME)]
    return [(name, value, None) for name, value in readings.items()]


def describe_unit_dim_reading(name: str, *, dim: str) -> MetricDescriptor:
    """Describe one of a unit dimension's readings by construction, as a rubric dimension is described.

    :param name: The reading's name: ``dim`` or ``dim + "_units"``.
    :param dim: The dimension it reads.
    :return: The descriptor: judge-mediated, the rate ranked higher-is-better on 0 to 1, the count a diagnostic.
    :raises ValueError: ``name`` is no reading of ``dim``.
    """
    rate, count = unit_dim_reading_names(dim)
    population = (
        "cells whose cut holds at least one unit the judge scored, no unit's call having failed; a cell with no unit "
        "carries none, never 0"
    )
    if name == rate:
        return MetricDescriptor(
            name=name,
            reader_name=f"Units passing ({dim})",
            data_type="numeric",
            family=RUBRIC_FAMILY,
            transferability_class="judge_mediated",
            attribution_scope="end_to_end",
            description=(
                f"Unit dimension {dim!r}: the share of a cell's units its judge passed, each unit judged on its own "
                f"segments and their tags. Ranked, higher is better. Read over {population}; a unit the judge could "
                "not tell is out of the denominator."
            ),
            higher_is_better=True,
            value_range=(0.0, 1.0),
            scale="ratio",
            formula="units passed / units scored",
        )
    if name == count:
        return MetricDescriptor(
            name=name,
            reader_name=f"Units scored ({dim})",
            data_type="numeric",
            family=RUBRIC_FAMILY,
            transferability_class="judge_mediated",
            attribution_scope="end_to_end",
            description=(
                f"Unit dimension {dim!r}: how many of a cell's units its judge scored, the n of its rate. A diagnostic, "
                f"with no better end. Read over {population}."
            ),
            higher_is_better=None,
            nonnegative=True,
            scale="ratio",
            formula="units scored",
            diagnostic=True,
        )
    raise ValueError(f"{name!r} is no reading of unit dimension {dim!r}; its readings are {rate!r} and {count!r}")


def unit_dim_instruments(rows: Iterable[tuple[str | None, str | None]]) -> dict[str, str]:
    """The unit dimension each unit reading belongs to, from ``(reading, unit_dim)`` pairs the projection's rows carry.

    :param rows: Each row's reading name and unit dimension; a row with no unit dimension is passed over.
    :return: ``{reading: dimension}``.
    :raises ValueError: A reading is named as one dimension's and another's, which the template's validation refuses.
    """
    found: dict[str, str] = {}
    for name, dim in rows:
        if name is None or dim is None:
            continue
        if not (name == dim or name == f"{dim}{UNIT_COUNT_SUFFIX}"):
            raise ValueError(f"{name!r} is no reading of unit dimension {dim!r}")
        if found.setdefault(name, dim) != dim:
            raise ValueError(f"unit reading {name!r} belongs to unit dimensions {found[name]!r} and {dim!r}")
    return found
