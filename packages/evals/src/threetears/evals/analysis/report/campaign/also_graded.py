"""A campaign page's Also graded table: each check no pass is made of, once, over the aspects that graded it."""

from __future__ import annotations

from threetears.evals.analysis.also_graded import AlsoGradedCheck, also_graded
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import DisclosureBlock, ReportBlock, TableBlock, TableCell, TableColumn
from threetears.evals.analysis.report.parts.appendix_words import (
    ALSO_GRADED_ALIKE,
    ALSO_GRADED_CHECK,
    ALSO_GRADED_LEAD,
    ALSO_GRADED_ON,
    ALSO_GRADED_TITLE,
    listed,
)
from threetears.evals.analysis.report.parts.tables import also_graded_cell
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import check_held, measure_name_of
from threetears.evals.kernel.metrics import goal_check_of

__all__ = ["also_graded_blocks"]


def also_graded_blocks(
    bundles: list[AnalysisContextBundle], arm_labels: dict[str, str], *, names: AspectNames, forms: PageForms
) -> list[ReportBlock]:
    """The table and how it reads.

    :param bundles: Each aspect's evidence, in the campaign's order.
    :param arm_labels: What the page calls each arm, by variant key, in the page's order.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :return: The blocks; none where no aspect's declared pass leaves a check out.
    """
    by_label = {bundle.aspect: bundle for bundle in bundles}
    checks: list[AlsoGradedCheck] = also_graded(bundles)
    if not checks:
        return []

    def said(name: str, aspect: str) -> str:
        bundle = by_label[aspect]
        described = bundle.measure_catalog.get(name)
        if described is None or goal_check_of(name) is not None:
            return label_case(measure_name_of(bundle, name))
        return label_case(check_held(name, described))

    read = {arm for check in checks for arm in check.arms}
    arms = [arm for arm in dict.fromkeys((*arm_labels, *sorted(read))) if arm in read]
    several = len(bundles) > 1
    rows = []
    for check in checks:
        row = {"check": TableCell(value=said(check.name, check.aspects[0]))}
        for arm in arms:
            held = check.arms.get(arm)
            row[arm] = (
                TableCell(value=None)
                if held is None
                else also_graded_cell(
                    held.passed,
                    held.graded,
                    held.rate,
                    [names(aspect) for aspect in held.missing],
                    apart=[names(aspect) for aspect in held.apart],
                    forms=forms,
                )
            )
        if several:
            row["aspects"] = TableCell(value=listed([names(aspect) for aspect in check.aspects]))
        rows.append(row)
    rows.sort(key=lambda row: row["check"].text)
    lead = f"{ALSO_GRADED_LEAD} {ALSO_GRADED_ALIKE}" if several else ALSO_GRADED_LEAD
    return [
        TableBlock(
            section="scorecard",
            name="also_graded",
            title=ALSO_GRADED_TITLE,
            columns=[
                TableColumn(key="check", header=ALSO_GRADED_CHECK),
                *(TableColumn(key=arm, header=arm_labels.get(arm, arm)) for arm in arms),
                *([TableColumn(key="aspects", header=ALSO_GRADED_ON)] if several else []),
            ],
            rows=rows,
            order="by the check's name",
            total_rows=len(rows),
            details=True,
        ),
        DisclosureBlock(section="scorecard", source="comparisons", text=lead),
    ]
