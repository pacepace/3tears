"""Page one's comparison table: each arm the call turns on against the control, aspect by aspect.

The document names the arms and the measures (``ReportDoc.compare``); code reads every figure in it, so no value on the
table is a writer's. A row is one aspect, one arm and one measure: what the control scored, what the arm scored, how
often luck alone would give that gap, and what that comes to
(:mod:`~threetears.evals.analysis.report.luck_words`). Rows are grouped by measure, the first the document names
first, and a unit every value of a group shares is said once, beside the group's name.

**What a row never invents.** An arm, or the control, that did not run on the aspect says so and has no verdict. A gap
with no luck figure (the arms were not paired case by case) says the figure was not measured and gives no verdict. An
aspect the measure was not read on for either arm has no row. A direction is the measure's own better way; one with
none says higher or lower.

Each value is spelled by the page's forms, as every other table of the page spells it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Literal

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.doc_page.model import DocCompare, DocCompareGroup, DocCompareRow
from threetears.evals.analysis.report.doc_page.words import (
    NO_VERDICT,
    NOT_READ,
    PASS_RATE_NAME,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.resolve import format_figure, held_figure
from threetears.evals.analysis.report.luck_words import (
    HOW_TO_READ_LUCK,
    LUCK_UNKNOWN,
    luck_band,
    luck_said,
    luck_verdict,
)
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.parts.tables import pass_rate_cell
from threetears.evals.analysis.report.parts.words import NOT_RUN
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import Contrast, ReportInput
from threetears.evals.analysis.report_margins import aspect_board
from threetears.evals.kernel.report_doc import PageCompare

__all__ = ["compare_table", "compared_measures"]

#: A value's number, then the unit its spelling carries after it (``$16 per 1,000 replies``); a percent stays with its
#: number.
_UNIT_AFTER = re.compile(r"^(?P<number>\S+)(?P<unit> .+)$")


def compared_measures(report_input: ReportInput, arm: str | None = None) -> list[str]:
    """The measures and judged dimensions the input compares with the control, each once: the corrected ones first.

    :param report_input: The report input.
    :param arm: The candidate they compare; None for any.
    :return: Their keys, which a document's ``compare.measures`` may name.
    """
    held = [*report_input.contrasts, *report_input.exploratory]
    return list(dict.fromkeys(contrast.measure for contrast in held if arm is None or contrast.arm == arm))


def _contrast(report_input: ReportInput, aspect: str | None, arm: str, measure: str) -> Contrast | None:
    """The one comparison of an arm on a measure on an aspect, a corrected one before an exploratory one."""
    return next(
        (
            contrast
            for contrast in (*report_input.contrasts, *report_input.exploratory)
            if (contrast.arm, contrast.measure) == (arm, measure) and contrast.aspect in (aspect, None)
        ),
        None,
    )


def _value(report_input: ReportInput, aspect: str | None, arm: str, measure: str, forms: PageForms) -> str | None:
    """One arm's figure on one aspect as the page spells it; None where the input holds none."""
    if measure == TRIAL_PASS_NAME:
        cell = pass_rate_cell(report_input, arm, aspect, forms=forms)
        return str(cell.value) if cell.value is not None else None
    family = "judged" if measure in report_input.judged else "measure"
    where = f"aspects.{aspect}." if aspect is not None else ""
    figure = held_figure(f"{where}{family}.{measure}.{arm}.mean", report_input)
    return format_figure(figure, forms=forms) if figure is not None else None


def _better(report_input: ReportInput, measure: str) -> bool | None:
    """Whether a higher figure is the better one: a pass rate's and a judged score's is, a measure's as it declares."""
    if measure == TRIAL_PASS_NAME or measure in report_input.judged:
        return True
    held = report_input.measures.get(measure)
    return held.higher_is_better if held is not None else None


def _ran(report_input: ReportInput, aspect: str | None, arm: str) -> bool:
    board = aspect_board(report_input, aspect)
    return not board or arm in board


def _row(
    report_input: ReportInput,
    aspect: tuple[str | None, str],
    arm: str,
    measure: str,
    look: PageLook,
    control: str,
    forms: PageForms,
) -> DocCompareRow | None:
    place, place_name = aspect
    values = {held: _value(report_input, place, held, measure, forms) for held in (control, arm)}
    if all(value is None for value in values.values()):
        return None
    said = {
        held: value if value is not None else NOT_READ if _ran(report_input, place, held) else NOT_RUN
        for held, value in values.items()
    }
    name = look.arm(arm).name
    contrast = _contrast(report_input, place, arm, measure)
    luck, so = "", NO_VERDICT
    strength: Literal["clear", "likely", "chance", "none"] = "none"
    if None not in values.values():
        luck = LUCK_UNKNOWN
        if contrast is not None and contrast.luck is not None and contrast.delta is not None:
            higher, up = _better(report_input, measure), contrast.delta > 0
            luck = luck_said(contrast.luck)
            so = luck_verdict(contrast.luck, name, better=None if higher is None else up is higher, up=up)
            strength = luck_band(contrast.luck)
    return DocCompareRow(
        aspect=label_case(place_name),
        arm=name,
        control_value=said[control],
        value=said[arm],
        luck=luck,
        so=so,
        strength=strength,
    )


def _unit_once(rows: Sequence[DocCompareRow]) -> tuple[list[DocCompareRow], str]:
    """The rows with the unit every value shares taken off each, and that unit; as they are where they share none."""
    values = [value for row in rows for value in (row.control_value, row.value) if value not in (NOT_RUN, NOT_READ)]
    matched = [_UNIT_AFTER.match(value) for value in values]
    units = {match["unit"] if match is not None else "" for match in matched}
    if len(units) != 1 or not (unit := units.pop()):
        return list(rows), ""
    return [
        row.model_copy(
            update={"control_value": row.control_value.removesuffix(unit), "value": row.value.removesuffix(unit)}
        )
        for row in rows
    ], unit.strip()


def _measure_name(report_input: ReportInput, measure: str, look: PageLook) -> str:
    if measure == TRIAL_PASS_NAME:
        return label_case(PASS_RATE_NAME)
    return label_case(look.reader("judged" if measure in report_input.judged else "measure", measure))


def compare_table(
    report_input: ReportInput, compare: PageCompare, look: PageLook, *, forms: PageForms
) -> DocCompare | None:
    """Page one's comparison table (this module's account).

    :param report_input: The report input the document was written from.
    :param compare: What the document compares; an arm or a measure the input does not hold draws no row.
    :param look: The page's look.
    :param forms: The page's forms, which spell each value.
    :return: The table; None where the input has no control, or nothing named has a figure on it.
    """
    control = look.control
    if control is None:
        return None
    arms = [arm for arm in compare.arms if arm in look.arms and arm != control.id]
    places: list[tuple[str | None, str]] = [
        (aspect.id, look.reader("aspect", aspect.id)) for aspect in report_input.aspects
    ] or [(None, "Every case")]
    groups = []
    for measure in compare.measures:
        read = [_row(report_input, place, arm, measure, look, control.id, forms) for place in places for arm in arms]
        rows, unit = _unit_once([row for row in read if row is not None])
        if rows:
            name = _measure_name(report_input, measure, look)
            groups.append(DocCompareGroup(measure=f"{name}, {unit}" if unit else name, rows=rows))
    if not groups:
        return None
    figured = any(row.luck not in ("", LUCK_UNKNOWN) for group in groups for row in group.rows)
    return DocCompare(
        control=control.name,
        arm=look.arm(arms[0]).name if len(arms) == 1 else "",
        several=len(arms) > 1,
        groups=groups,
        reading=HOW_TO_READ_LUCK if figured else "",
    )
