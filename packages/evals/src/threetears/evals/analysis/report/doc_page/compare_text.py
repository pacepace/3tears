"""Page one's strip and its comparison table as text, for the writers that lay a page out in lines (Markdown and the
page text). The table is headers and rows: one table where it compares one measure, headed as the page heads it; with two, each group under a row naming its
measure. What the page draws is said in words: how big each change could be, or why that is not held."""

from __future__ import annotations

from threetears.evals.analysis.report.doc_page.model import DocCompare, DocStripPart
from threetears.evals.analysis.report.doc_page.words import (
    COMPARE_CANDIDATE,
    COMPARE_OPTION,
    COMPARE_PLACE,
)
from threetears.evals.analysis.report.luck_words import LUCK_HEADER, SO_HEADER, likely_range_head
from threetears.evals.analysis.report.md_parts import one_line

__all__ = ["compare_rows", "range_head", "strip_lines"]


def range_head(compare: DocCompare) -> str:
    """What the ranges the table draws are, and how many comparisons they are adjusted for where that is the same for each.

    :param compare: The table.
    :return: ``Likely range (adjusted for 16 comparisons)``, or ``Likely range``.
    """
    return likely_range_head(
        [row.range.adjusted for group in compare.groups for row in group.rows if row.range is not None]
    )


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
        range_head(compare),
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


def strip_lines(part: DocStripPart, *, bold: bool = False) -> list[str]:
    """One answer of the strip as lines: its title and its answer on one, or its title, then a line each.

    :param part: The answer.
    :param bold: Whether to set the title bold.
    :return: The lines, unindented and not escaped.
    """
    title = f"**{one_line(part.title)}:**" if bold else f"{one_line(part.title)}:"
    lines = part.text.splitlines()
    return [f"{title} {lines[0]}"] if len(lines) == 1 else [title, *map(one_line, lines)]
