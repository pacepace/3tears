"""The words code writes in the record half of a written page: each fold's one-line summary, the lines that gather rows
which say one thing, and a setting said in words.

Every fold opens on a title and a summary of what is inside and how much, so the closed record reads as a short list. A
row that is the same in every arm, or a comparison that shows no difference at all, is said in a line with its fellows
rather than given a row of its own: nothing is left out, and the rows left are the ones worth looking up. Held here so
the HTML page and the Markdown say them alike and a translation replaces them in one place.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

__all__ = [
    "ALIKE_NOTE",
    "ARMS_SAID",
    "ARM_NOT_HERE",
    "ARROWS",
    "ARROWS_NOTE",
    "CHECKS_SAID",
    "COMPARED_SAID",
    "CONFOUNDS_NOTE",
    "EXPLORATORY_LEAD",
    "EXPLORATORY_TITLE",
    "FIGURES_LAID_ORDER",
    "FINDINGS_SAID",
    "LEVEL_NOTE",
    "METHOD_SAID",
    "MODEL_HEADER",
    "NOT_STATED",
    "NO_CHANGE_INTERVAL",
    "NO_CHANGE_NOTE",
    "OMITTED_SAID",
    "ORDER_NOTE",
    "RESULTS_SAID",
    "ROWS_SAID",
    "SAME_ARMS_NOTE",
    "SERVED_BY_HEADER",
    "SETTING_HEADER",
    "STORED_HEADER",
    "STRICT_AGREES",
    "STRICT_INTERVAL",
    "STRICT_WITHIN",
    "TOOLS_HEADER",
    "UNTESTED_NOTE",
    "VERDICT_HEADER",
    "ZERO_NOTE",
    "counted",
    "listed",
]

#: Which way a measure is better, as the mark after its name.
ARROWS: Final[dict[str, str]] = {"higher": "↑", "lower": "↓"}

#: What the marks mean, and the order the rows are in where comparisons hold luck figures, said once at the head of the
#: results.
ARROWS_NOTE: Final = "↑ higher is better, ↓ lower is better."
ORDER_NOTE: Final = (
    "After the pass rate, the differences luck is least likely to explain come first, and measures with no luck figure "
    "last."
)

#: The order of a table turned a figure per row, in words.
FIGURES_LAID_ORDER: Final = "the pass rate first, then the least likely by luck; the arms as columns in their order"

#: The rows a results table gathers: a measure at zero in every arm, and one that reads the same in every arm.
ZERO_NOTE: Final = "Zero in every arm: {names}."
ALIKE_NOTE: Final = "The same in every arm: {names}."

#: The rows of the arms table that are the same for every arm.
SAME_ARMS_NOTE: Final = "The same for every arm: {names}."

#: An arm that holds no figure on an aspect takes no column there.
ARM_NOT_HERE: Final = "No figures here for {arms}."

#: The exploratory comparisons' table: its title, and how to read it.
EXPLORATORY_TITLE: Final = "Every other comparison"
EXPLORATORY_LEAD: Final = (
    "Exploratory: leads to follow up, never what the question was decided on. Among this many, a few look unlikely by "
    "luck alone."
)

#: The head of the column saying what a comparison comes to, and of the interval its strict test reads.
VERDICT_HEADER: Final = "So"
STRICT_INTERVAL: Final = "Strict interval"

#: What the strict, corrected test adds to a verdict luck gives: that it separates the arms too, or that it places the
#: change within the declared margin.
STRICT_AGREES: Final = "strict test agrees"
STRICT_WITHIN: Final = "within the margin"

#: A comparisons table's columns that say one thing on every row, said once under its heading.
LEVEL_NOTE: Final = "Strict intervals are at {level}."
CONFOUNDS_NOTE: Final = "Also differed from the control on {arms}: {confounds}."

#: The comparisons a table gathers: no change at all, and none tested.
NO_CHANGE_NOTE: Final = "No change at all on {arm}: {names}."
NO_CHANGE_INTERVAL: Final = " (strict interval {interval})"
UNTESTED_NOTE: Final = "Not tested on {arm}: {names}."

#: The arms table's heads.
SETTING_HEADER: Final = "What"
MODEL_HEADER: Final = "Model"
STORED_HEADER: Final = "Settings as stored"
SERVED_BY_HEADER: Final = "Model served by"
TOOLS_HEADER: Final = "Tool spend at"

#: A setting only another arm states: the campaign recorded nothing for it here, never that it was off.
NOT_STATED: Final = "not stated"

#: Each fold's summary, after its title.
ARMS_SAID: Final = "{arms}: what each ran, who served it, what it cost"
RESULTS_SAID: Final = "{measures} on {arms}"
COMPARED_SAID: Final = "{comparisons}{bands}"
ROWS_SAID: Final = "{rows}"
OMITTED_SAID: Final = "{count} the analyst saw and set aside"
METHOD_SAID: Final = "{count} on how it was run and read"
CHECKS_SAID: Final = "{count}, each with the rule code runs"
FINDINGS_SAID: Final = "{count} the editor left open"


def counted(count: int, one: str, many: str = "") -> str:
    """A count with its noun: ``1 arm``, ``3 arms``.

    :param count: How many.
    :param one: The noun for one.
    :param many: The noun for any other count; ``one`` with an ``s`` by default.
    :return: The count in words.
    """
    return f"{count} {one if count == 1 else many or one + 's'}"


def listed(names: Sequence[str]) -> str:
    """Names in a sentence: ``A``, ``A and B``, ``A, B and C``.

    :param names: The names, one at least.
    :return: The list.
    """
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
