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
    "every_check_said",
    "pass_said",
    "ADDS_LEAD",
    "LEAVES_OUT_LEAD",
    "TEXT_HEADING",
    "WHOLE_LEAD",
    "ABOUT_THE_TEST",
    "ABOUT",
    "AGAINST",
    "ALIKE_NOTE",
    "ARMS_SAID",
    "ARM_NOT_HERE",
    "ARROWS",
    "ARROWS_NOTE",
    "AT_LEAST_THIS",
    "CHECKS_SAID",
    "COMPARED_SAID",
    "CONFOUNDS_NOTE",
    "COULD_BE_CHANCE",
    "COMPARED_WITH_TITLE",
    "EXPECTED_BY_LUCK",
    "PAIRS_TITLE",
    "PAIR_OF",
    "EXPLORATORY_LEAD",
    "EXPLORATORY_TITLE",
    "FEWER_THAN_ONE",
    "FIGURES_LAID_ORDER",
    "FINDINGS_SAID",
    "IN_FAVOUR",
    "METHOD_SAID",
    "MODEL_HEADER",
    "NOTHING_THERE",
    "NOT_STATED",
    "NO_CHANGE_NOTE",
    "NO_DIRECTION",
    "OF_WHICH",
    "OMITTED_SAID",
    "ON",
    "ORDER_NOTE",
    "PASS_APART",
    "PASS_CHECKED",
    "PASS_FINISHED",
    "PASS_JUDGED",
    "PASS_MUST",
    "PASS_NOT",
    "PASS_NOTHING",
    "PASS_RULE_HEADER",
    "PASS_RULE_TITLE",
    "PASS_SCORED",
    "RANGE_HEADER",
    "RESULTS_SAID",
    "ROWS_SAID",
    "SAME_ARMS_NOTE",
    "SERVED_BY_HEADER",
    "SETTING_HEADER",
    "STORED_HEADER",
    "STRICTER_LEAD",
    "STRICTER_LEVEL",
    "STRICTER_ON_EACH",
    "STRICTER_SAID",
    "STRICTER_TITLE",
    "STRICT_CALLS",
    "STRICT_CALL_HEADER",
    "STRICT_INTERVAL",
    "STRICT_LEVEL_HEADER",
    "TOOLS_HEADER",
    "UNTESTED_NOTE",
    "ZERO_NOTE",
    "counted",
    "listed",
    "ALSO_GRADED_ALIKE",
    "ALSO_GRADED_CHECK",
    "ALSO_GRADED_COUNT",
    "ALSO_GRADED_LEAD",
    "ALSO_GRADED_MISSING",
    "ALSO_GRADED_ON",
    "ALSO_GRADED_SAID",
    "ALSO_GRADED_TITLE",
    "EVERY_CHECK_ARM",
    "EVERY_CHECK_SAID",
    "PASS_GUARDRAILS",
    "PASS_LATE",
    "PASS_OUTSIDE",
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
SAME_ARMS_NOTE: Final = "The same for every arm. {names}."

#: A setting too long for a cell, in its own fold: its heading, each sentence it changes in the text it is read against,
#: and what opens the text whole.
TEXT_HEADING: Final = "{arm}: {setting}"
ADDS_LEAD: Final = "Added to {base}'s: {words}"
LEAVES_OUT_LEAD: Final = "Left out of {base}'s: {words}"
WHOLE_LEAD: Final = "The whole text, the entries the arms differ in first:"

#: An arm that holds no figure on an aspect takes no column there.
ARM_NOT_HERE: Final = "No figures here for {arms}."

#: The table of the comparisons the campaign's question was not decided on.
EXPLORATORY_TITLE: Final = "Everything else compared with the control"
#: The same in a campaign with no control: against its reference arm, or, with none marked, a pair at a time.
COMPARED_WITH_TITLE: Final = "Everything compared with {base}"
PAIRS_TITLE: Final = "The versions compared in pairs"
PAIR_OF: Final = "{arm} against {base}"
EXPLORATORY_LEAD: Final = "Leads to follow up: the question was not decided on any of these."

#: What luck alone would make of this many comparisons, beside what was found: the warning a list this long needs.
EXPECTED_BY_LUCK: Final = (
    "If the arms were identical, luck alone would make {likely} of these {compared} read likely or better, {clear} of "
    "them clear. In fact {found_likely} did, {found_clear} of them clear."
)
ABOUT: Final = "about {count}"
FEWER_THAN_ONE: Final = "fewer than one"

#: An arm's comparisons in groups: what a reader asking which measures got better looks for.
IN_FAVOUR: Final = "In its favour"
AGAINST: Final = "Against it"
NO_DIRECTION: Final = "Different, with no better direction"
COULD_BE_CHANCE: Final = "Could be chance"
NOTHING_THERE: Final = "Nothing."

#: The head of the column that gives the range of real gaps the evidence leaves likely.
RANGE_HEADER: Final = "Likely range"

#: The stricter test's own fold: its title, by how many comparisons it allows for, what it is for, and its heads.
STRICTER_TITLE: Final = "Stricter test, allowing for {comparisons}"
STRICTER_ON_EACH: Final = "{counts} comparisons on each aspect"
STRICTER_LEAD: Final = (
    "Automatic gates and early stopping use this test. It has to be right about all the comparisons at once, so it "
    "asks for far more evidence before it calls a difference, and calls fewer. What it leaves uncalled may still be "
    "real: the luck figure above says how likely."
)
STRICTER_SAID: Final = "it calls {called} of {tested}"
STRICTER_LEVEL: Final = "Its intervals are {level} intervals."
STRICT_INTERVAL: Final = "Stricter interval"
STRICT_LEVEL_HEADER: Final = "Its confidence"
STRICT_CALL_HEADER: Final = "It calls"
STRICT_CALLS: Final[dict[str, str]] = {
    "improved": "Better",
    "regressed": "Worse",
    "equivalent": "Within the margin",
    "not_separated": "No call",
    "untested": "Not tested",
}
#: What else differed from the control, and the arms or aspects a line holds on.
CONFOUNDS_NOTE: Final = "Also differed from the control{on}: {confounds}."
ON: Final = " on {places}"

#: The comparisons a table gathers: no change at all, and none tested.
NO_CHANGE_NOTE: Final = "No change at all{on}: {names}."
UNTESTED_NOTE: Final = "Not tested{on}: {names}."

#: What is measured of the test rather than of the arm: its own spend and the calls it lost.
ABOUT_THE_TEST: Final = "About the test itself, not the arm"

#: What an arm's cost is made of, a row each under the cost.
AT_LEAST_THIS: Final = "at least: some of it was not priced"
OF_WHICH: Final = "of which: {source}"

#: What a pass is, in words, at the head of Method: its title, and the sentences each aspect's rule is said in.
PASS_RULE_TITLE: Final = "What a pass is"
PASS_RULE_HEADER: Final = "A trial passes when"
PASS_FINISHED: Final = "the arm answered, and all of these hold."
PASS_CHECKED: Final = "Code checks: {names}."
PASS_NOT: Final = "Must not be true: {names}."
PASS_MUST: Final = "Must be true: {names}."
PASS_JUDGED: Final = "The judge says yes to each of: {names}."
PASS_SCORED: Final = "The judge scores at least {threshold} out of 5 on each of: {names}."
PASS_APART: Final = "Judged too, but never fails a trial: {names}."
#: Where the aspect declares the checks its pass is made of: what else was graded, and what the trials came to with every
#: check counted, after the line that says the pass was chosen late, where it was.
PASS_OUTSIDE: Final = "Graded too, but never part of a pass: {names}."
PASS_GUARDRAILS: Final = "Guardrails, each decided on its own: {names}."
PASS_LATE: Final = "This pass was chosen after the results."
EVERY_CHECK_SAID: Final = "Passed with every check counted: {arms}."
EVERY_CHECK_ARM: Final = "{arm}, {passed} of {usable}"
PASS_NOTHING: Final = "the arm answered. Nothing else was set that could fail it."

#: The checks no pass is made of, each once a campaign: the table's title, what its fold says is inside, how it reads, its
#: heads, and what stands beside an arm's count where a check did not grade it on every aspect the row is over.
ALSO_GRADED_TITLE: Final = "Also graded"
ALSO_GRADED_SAID: Final = "{checks} that no pass counts"
ALSO_GRADED_LEAD: Final = "No trial fails on any of these."
ALSO_GRADED_ALIKE: Final = "Where a check was graded on several tests, its rate weighs each test alike."
ALSO_GRADED_CHECK: Final = "Check"
ALSO_GRADED_ON: Final = "Graded on"
ALSO_GRADED_COUNT: Final = "{passed} of {graded}"
ALSO_GRADED_MISSING: Final = "not graded on {places}"

#: The arms table's heads.
SETTING_HEADER: Final = "What"
MODEL_HEADER: Final = "Model"
STORED_HEADER: Final = "Settings as stored"
SERVED_BY_HEADER: Final = "Model served by"
TOOLS_HEADER: Final = "Paid tools used"

#: A setting only another arm states: the campaign recorded nothing for it here, never that it was off.
NOT_STATED: Final = "not stated"

#: Each fold's summary, after its title.
ARMS_SAID: Final = "{arms}: what each ran, who served it, what it cost"
RESULTS_SAID: Final = "{measures} on {arms}"
COMPARED_SAID: Final = "{comparisons}{bands}"
ROWS_SAID: Final = "{rows}"
OMITTED_SAID: Final = "{count} the analyst saw and set aside"
METHOD_SAID: Final = "{count} on how it was run and read"
CHECKS_SAID: Final = "{count} run by code, each with its rule"
FINDINGS_SAID: Final = "{count} the editor left open"


def pass_said(
    *,
    threshold: int,
    checks: Sequence[str] = (),
    must: Sequence[str] = (),
    never: Sequence[str] = (),
    judged: Sequence[str] = (),
    scored: Sequence[str] = (),
    outside: Sequence[str] = (),
    boundary: Sequence[str] = (),
    guardrails: Sequence[str] = (),
) -> str:
    """What a pass is on one aspect, as every page says it after :data:`PASS_RULE_HEADER`: what it holds a trial to, then
    what was graded and fails none, each by the name the page's tables use.

    :param threshold: The level a scored dimension must reach.
    :param checks: What code checks.
    :param must: The measures that must be true.
    :param never: The measures that must not be.
    :param judged: The dimensions a judge answers yes or no.
    :param scored: The dimensions a judge scores 1 to 5.
    :param outside: What a declared pass leaves out.
    :param boundary: The judged guardrails.
    :param guardrails: The check measures declared guardrails, which a declared pass never holds.
    :return: The sentences.
    """
    held = [
        part.format(names="; ".join(names), threshold=threshold)
        for part, names in (
            (PASS_CHECKED, checks),
            (PASS_MUST, must),
            (PASS_NOT, never),
            (PASS_JUDGED, judged),
            (PASS_SCORED, scored),
        )
        if names
    ]
    apart = [
        part.format(names="; ".join(names))
        for part, names in ((PASS_OUTSIDE, outside), (PASS_APART, boundary), (PASS_GUARDRAILS, guardrails))
        if names
    ]
    return " ".join([PASS_FINISHED if held else PASS_NOTHING, *held, *apart])


def every_check_said(counts: Sequence[tuple[str, str, str]], *, late: bool) -> str:
    """What each arm's trials came to with every check counted, said wherever an aspect declares what its pass is made
    of, and that the pass was chosen after the results, where it was.

    :param counts: Each arm's name, the trials that held every check and the trials every check decided, as the page
        prints them.
    :param late: Whether the pass was declared after the aspect's first result.
    :return: The sentences; empty with neither to say.
    """
    arms = "; ".join(EVERY_CHECK_ARM.format(arm=arm, passed=passed, usable=usable) for arm, passed, usable in counts)
    said = [EVERY_CHECK_SAID.format(arms=arms)] if counts else []
    return " ".join([*([PASS_LATE] if late else []), *said])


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
