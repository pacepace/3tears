"""Page one's comparison table as headers and rows of text, for the writers that lay a table out in pipes (Markdown and
the page text): one table where it compares one measure, headed as the page heads it; with two, each group under a row naming its
measure. What the page draws is said in words: how big each change could be, or why that is not held."""

from __future__ import annotations

from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.doc_page.words import (
    COMPARE_CANDIDATE,
    COMPARE_OPTION,
    COMPARE_PLACE,
    RANGE_HEADER,
)
from threetears.evals.analysis.report.luck_words import LUCK_HEADER, SO_HEADER

__all__ = ["compare_rows"]


def compare_rows(compare: DocCompare) -> tuple[list[str], list[list[str]]]:
    """The table's headers and rows.

    :param compare: The table.
    :return: The headers, then each row's cells in their order; a dash where a cell holds nothing.
    """
    one = len(compare.groups) == 1
    headers = [
        compare.groups[0].head if one else COMPARE_PLACE,
        compare.control,
        compare.arm if not compare.several else COMPARE_CANDIDATE if compare.controlled else COMPARE_OPTION,
        RANGE_HEADER,
        LUCK_HEADER,
        SO_HEADER,
    ]
    rows: list[list[str]] = []
    for group in compare.groups:
        if not one:
            rows.append([group.head, *[""] * (len(headers) - 1)])
        rows += [
            [
                ", ".join(part for part in (row.aspect, row.arm if compare.several else "", row.over) if part),
                row.control_value,
                row.value,
                row.range.text if row.range is not None else row.no_range or "—",
                row.luck or "—",
                row.so,
            ]
            for row in group.rows
        ]
        if group.quiet:
            rows.append([group.quiet, *[""] * (len(headers) - 1)])
    return headers, rows
