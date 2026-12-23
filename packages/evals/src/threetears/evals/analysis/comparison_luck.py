"""How likely luck is for one comparison a bundle holds, read off its per-case values.

The one reader of it: the analyst's report input states a contrast's luck from here, and code's own page of the same
bundle does too, so the two pages never give one gap two figures, or withhold it on one and print it on the other. The
parts of an arm's cost are read here as well, over the counts the cost's own comparison is (:func:`cost_observations`),
so a cost whose luck is withheld never has it printed for a part.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Literal

from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    AnalysisContextBundle,
    ArmCases,
    FamilyComparison,
    FloorContrast,
)
from threetears.evals.analysis.luck import luck_misled, luck_p, luck_range
from threetears.evals.analysis.stats import contrast_cases

__all__ = [
    "Observations",
    "cells_read",
    "comparison_luck",
    "cost_observations",
    "luck_over_rigs",
    "luck_read",
    "paired_luck",
]

#: How many trials each per-case value averages, the control's and the arm's; None where not recorded.
type Observations = tuple[Sequence[int], Sequence[int]] | None


def comparison_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast holds of luck (:func:`luck_read`), from its per-case values.

    A comparison carries them, and how many observations each averages. A bundle stored before every paired comparison
    did holds them only where the reading declares a range: cost declares none, and its values are then the floor
    contrast's on the same arm; and how many trials each value averages is then the pass rate's own count, every trial
    of the arm on the case.
    """
    floors = [one for one in aspect.floor_contrasts if one.contrast.variant_key == comparison.contrast.variant_key]
    every = _every_trial(floors)
    if comparison.sample is not None:
        return luck_read(comparison.sample, comparison.case_observations or every)
    same = (one for one in floors if (one.reading, one.name) == (comparison.reading, comparison.name))
    floor = next(same, None)
    if floor is None or floor.test != "paired":
        return {}
    return luck_read(floor.case_values, floor.case_observations or every)


def _every_trial(floors: Sequence[FloorContrast]) -> Observations:
    """Every trial of the two arms on each case, as the pass rate's paired contrast counts them; None where none does."""
    return next((one.case_trials for one in floors if one.case_trials is not None and one.test == "paired"), None)


def cost_observations(aspect: AnalysisContextBundle, control: str, arm: str) -> list[Observations]:
    """How many replies each per-case cost of two arms averages: what the luck of their cost, and of any part of it, is
    read over (:func:`paired_luck`).

    With a control they are its cost contrast's, held whether or not the question asks about cost; with none, the arms'
    own cells'.

    :param aspect: The aspect's evidence.
    :param control: The variant key of the arm read against.
    :param arm: The compared arm's.
    :return: One entry per rig both ran under; empty where the bundle compares no cost of theirs.
    """
    floors = [
        one
        for one in aspect.floor_contrasts
        if (one.control.variant_key, one.contrast.variant_key) == (control, arm) and one.test == "paired"
    ]
    costs = [one for one in floors if (one.reading, one.name) == ("measure", FLOOR_COST_MEASURE)]
    if costs:
        return [one.case_observations or _every_trial(floors) for one in costs]
    cells = aspect.multiple_comparisons.arm_cases
    return [
        cells_read((first, second), "measure", FLOOR_COST_MEASURE)[1]
        for first in cells
        for second in cells
        if (first.variant_key, second.variant_key) == (control, arm)
        and first.apparatus_class_id == second.apparatus_class_id
        and all(FLOOR_COST_MEASURE in cell.values.get("measure", {}) for cell in (first, second))
    ]


def cells_read(
    cells: tuple[ArmCases, ArmCases], kind: Literal["trial", "measure", "judged"], name: str
) -> tuple[tuple[list[float], list[float]], tuple[list[int], list[int]], bool]:
    """Two arms' cells on a reading both hold, case by case.

    :param cells: The cell read against, and the compared one.
    :param kind: The kind of reading.
    :param name: Its key.
    :return: Each side's values, how many observations each averages, and whether the two are one-to-one, over the cases
        a contrast reads (:func:`~threetears.evals.analysis.stats.contrast_cases`).
    """
    theirs, ours = (
        {case: read for case, read in zip(cell.cases, cell.values[kind][name], strict=True) if read is not None}
        for cell in cells
    )
    before, after, paired = contrast_cases(theirs, ours)
    return (
        ([theirs[case][0] for case in before], [ours[case][0] for case in after]),
        ([theirs[case][1] for case in before], [ours[case][1] for case in after]),
        paired,
    )


def _withheld(observations: Observations) -> bool:
    """Whether a paired gap's luck is withheld: its two sides average too different numbers of trials."""
    return observations is not None and luck_misled(*observations)


def paired_luck(sample: tuple[Sequence[float], Sequence[float]], observations: Observations) -> float | None:
    """How often luck alone would give a paired gap, exactly where :func:`luck_read` states it: for a gap whose other
    figures nobody prints.

    :param sample: The control's and the arm's per-case values, aligned.
    :param observations: How many trials each value averages; None where not recorded, which withholds nothing.
    :return: The luck; None for no case, and where it is withheld.
    """
    return None if _withheld(observations) else luck_p(*sample, paired=True)


def luck_over_rigs(
    sample: tuple[Sequence[float], Sequence[float]], observations: Sequence[Observations]
) -> float | None:
    """A paired gap's luck (:func:`paired_luck`) where its values were read under several rigs: withheld where any rig
    would withhold it, since the values average every rig's trials together.

    :param sample: The control's and the arm's per-case values, aligned.
    :param observations: How many trials each value averages, one entry per rig; empty where not recorded, which
        withholds nothing.
    :return: The luck; None for no case, and where it is withheld under any rig.
    """
    lucks = [paired_luck(sample, counts) for counts in observations or [None]]
    return None if None in lucks else lucks[0]


def luck_read(sample: tuple[Sequence[float], Sequence[float]] | None, observations: Observations) -> dict[str, Any]:
    """How often luck alone would give a paired gap (:func:`luck_p`), how big the gap could be (:func:`luck_range`), and
    the control's mean over the cases both read, as a contrast holds them; or why the first two are withheld.

    :param sample: The control's and the arm's per-case values, aligned; None where the arms were not paired, or the
        values are not held.
    :param observations: How many trials each value averages, on each side; None where not recorded, which withholds
        nothing.
    :return: The contrast's fields, empty for no sample.
    """
    if sample is None or not sample[0]:
        return {}
    control, arm = sample
    base = {"baseline": math.fsum(control) / len(control), "baseline_n_cases": len(control)}
    if _withheld(observations):
        return {**base, "luck_withheld": "repeats"}
    return {**base, "luck": luck_p(control, arm, paired=True), "luck_range": luck_range(control, arm, paired=True)}
