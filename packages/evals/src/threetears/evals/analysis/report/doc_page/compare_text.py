"""Page one's comparison table as headers and rows of text, for the writers that lay a table out in pipes (Markdown and
the page text): one table where it compares one measure, headed by its name as the page heads it; with two, each group
under a row naming its measure."""

from __future__ import annotations

from threetears.evals.analysis.report.doc_page.model import DocCompare
from threetears.evals.analysis.report.doc_page.words import COMPARE_CANDIDATE, COMPARE_PLACE, COMPARE_SCORED, SO_HEADER
from threetears.evals.analysis.report.luck_words import LUCK_HEADER

__all__ = ["compare_rows"]


def compare_rows(compare: DocCompare) -> tuple[list[str], list[list[str]]]:
    """The table's headers and rows.

    :param compare: The table.
    :return: The headers, then each row's cells in their order; a dash where a cell holds nothing.
    """
    one = len(compare.groups) == 1
    named = [COMPARE_CANDIDATE] if compare.several else []
    headers = [
        compare.groups[0].measure if one else COMPARE_PLACE,
        *named,
        compare.control,
        compare.arm if not compare.several else COMPARE_SCORED,
        LUCK_HEADER,
        SO_HEADER,
    ]
    rows: list[list[str]] = []
    for group in compare.groups:
        if not one:
            rows.append([group.measure, *[""] * (len(headers) - 1)])
        rows += [
            [
                row.aspect,
                *([row.arm] if compare.several else []),
                row.control_value,
                row.value,
                row.luck or "—",
                row.so,
            ]
            for row in group.rows
        ]
    return headers, rows
