"""What a cost is as a multiple of the control's: one gap, and the least and most of them over the aspects.

A page that compares spend says the multiple, since "3.4 times" is what a reader carries away and a verdict repeated on
three rows is not. The multiple is the arm's mean over the control's on the contrast's own measure and aspect, the two
figures every table prints there, and is read only for money spent: a ratio of two rates or two scores says nothing a
reader can use, and a measure whose control spent nothing has none.

- ``aspects.<aspect>.contrast.<arm>.<measure>.multiple``: one aspect's.
- ``multiples.<arm>.<measure>``: from the least to the most over every aspect the arm is compared on, so a headline states
  a range it never typed; one figure where a single aspect holds one.
"""

from __future__ import annotations

from collections.abc import Iterable

from threetears.evals.analysis.report.keys.figure import MULTIPLE_UNIT, Figure
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.report_margins import on_aspect

__all__ = ["cost_multiple", "cost_multiples", "multiplied_arms", "multiplied_measures"]

#: The units a measure of money states its figures in.
_DOLLARS = frozenset({"usd", "usd_per_1k", "usd_per_1m", "dollars"})


def cost_multiple(report_input: ReportInput, contrast: Contrast) -> float | None:
    """A contrast's arm's cost as a multiple of the control's, on its measure and aspect.

    :param report_input: The report input.
    :param contrast: One of its contrasts, corrected or exploratory.
    :return: The multiple; None where the measure is not money spent, or either mean is not held or not above zero.
    """
    measure = report_input.measures.get(contrast.measure)
    if measure is None or measure.unit not in _DOLLARS or measure.higher_is_better is True:
        return None
    base = report_input.base_arm
    control = contrast.control or (base.id if base is not None else None)
    stats = on_aspect(report_input, measure, contrast.aspect)
    means = [stats[arm].mean if arm in stats else None for arm in (contrast.arm, control or "")]
    spent, against = (float(mean) if mean is not None else 0.0 for mean in means)
    return spent / against if spent > 0 and against > 0 else None


def _held(report_input: ReportInput, arm: str) -> dict[str, list[float]]:
    """Each measure's multiples for an arm, one per aspect that holds one, in the input's order."""
    found: dict[str, list[float]] = {}
    if report_input.base_arm is None:
        # Each contrast is then from an arm of its own, and a range over them would be a multiple of none.
        return found
    for contrast in (*report_input.contrasts, *report_input.exploratory):
        if contrast.arm == arm and (multiple := cost_multiple(report_input, contrast)) is not None:
            found.setdefault(contrast.measure, []).append(multiple)
    return found


def multiplied_arms(report_input: ReportInput) -> Iterable[str]:
    """The candidates whose cost reads as a multiple of the control's, in the input's order."""
    return [arm.id for arm in report_input.arms if arm.role != "control" and _held(report_input, arm.id)]


def multiplied_measures(report_input: ReportInput, prior: tuple[str, ...]) -> Iterable[str]:
    """The measures of money spent an arm's cost reads as a multiple on, the arm the key's part before."""
    return _held(report_input, prior[0])


def cost_multiples(report_input: ReportInput, values: tuple[str, ...], path: str) -> Figure:
    """An arm's cost as a multiple of the control's, from the least to the most over the aspects it is compared on.

    :param report_input: The report input.
    :param values: The arm and the measure, by id.
    :param path: The key.
    :return: The range; one figure where one aspect holds one.
    """
    arm, measure = values
    held = _held(report_input, arm)[measure]
    if len(held) == 1:
        return Figure(path=path, kind="number", value=held[0], scale="plain", unit=MULTIPLE_UNIT)
    return Figure(path=path, kind="interval", value=(min(held), max(held)), scale="plain", unit=MULTIPLE_UNIT)
