"""How likely luck is for one comparison a bundle holds, read off its per-case values.

The one reader of it: the analyst's report input states a contrast's luck from here, and code's own page of the same
bundle does too, so the two pages never give one gap two figures, or withhold it on one and print it on the other.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, FamilyComparison
from threetears.evals.analysis.stats import luck_misled, luck_p, luck_range

__all__ = ["comparison_luck", "luck_read"]


def comparison_luck(aspect: AnalysisContextBundle, comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast holds of luck (:func:`luck_read`), from its per-case values.

    A comparison carries them, and how many observations each averages. A bundle stored before every paired comparison
    did holds them only where the reading declares a range: cost declares none, and its values are then the floor
    contrast's on the same arm; and how many trials each value averages is then the pass rate's own count, every trial
    of the arm on the case.
    """
    floors = [one for one in aspect.floor_contrasts if one.contrast.variant_key == comparison.contrast.variant_key]
    every = next((one.case_trials for one in floors if one.case_trials is not None and one.test == "paired"), None)
    if comparison.sample is not None:
        return luck_read(comparison.sample, comparison.case_observations or every)
    same = (one for one in floors if (one.reading, one.name) == (comparison.reading, comparison.name))
    floor = next(same, None)
    if floor is None or floor.test != "paired":
        return {}
    return luck_read(floor.case_values, floor.case_observations or every)


def luck_read(
    sample: tuple[Sequence[float], Sequence[float]] | None, observations: tuple[Sequence[int], Sequence[int]] | None
) -> dict[str, Any]:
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
    if observations is not None and luck_misled(*observations):
        return {**base, "luck_withheld": "repeats"}
    return {**base, "luck": luck_p(control, arm, paired=True), "luck_range": luck_range(control, arm, paired=True)}
