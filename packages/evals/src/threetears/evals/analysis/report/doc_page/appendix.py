"""What the appendix's writers read off a page beyond its tables: whose comparisons come first, and what a pass is.

The HTML page and the Markdown both read it here, so the two list the same arm first and state one pass rule.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report.doc_page.model import DocPage, DocTerm
from threetears.evals.analysis.report.parts.full_results import PASS_RULES

__all__ = ["first_arm", "pass_rules", "result_tables"]

#: A Method term that says what a pass is, and the engine's notation, which says it to nobody who does not know it.
_PASS_TERM = re.compile(r"\bpass(?:es|ed|ing)?\b", re.IGNORECASE)
_NOTATION = "pass^k"


def first_arm(page: DocPage) -> str:
    """The arm whose comparisons are listed first: the one page one's table compares, by its name.

    :param page: The page.
    :return: The arm's name; empty where the page compares none.
    """
    if page.compare is None:
        return ""
    rows = [row for group in page.compare.groups for row in group.rows]
    return page.compare.arm or (rows[0].arm if rows else "")


def result_tables(page: DocPage) -> list[TableBlock]:
    """The Full results tables that take a fold each: every one but the pass rules, which open Method.

    :param page: The page.
    :return: The tables, in order.
    """
    return [table for table in page.full_results if table.name != PASS_RULES]


def pass_rules(page: DocPage) -> TableBlock | None:
    """What a pass is on each aspect, in words, for the head of Method; none where the analyst's own Method term says it
    in words already. A term that says it only in the engine's notation (``pass^k``) does not.

    :param page: The page.
    :return: The table of rules, an aspect a row; None where there is none to state.
    """
    if _worded(page.method):
        return None
    return next((table for table in page.full_results if table.name == PASS_RULES), None)


def _worded(method: Sequence[DocTerm]) -> bool:
    return any(_PASS_TERM.search(term.term) and _NOTATION not in term.text for term in method)
