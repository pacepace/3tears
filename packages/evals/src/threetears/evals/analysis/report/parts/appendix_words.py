"""The words code writes in the record half of a written page: each fold's one-line summary, the lines that gather rows
which say one thing, and a setting said in words.

Every fold opens on a title and a summary of what is inside and how much, so the closed record reads as a short list. A
row that is the same in every arm, or a comparison that shows no difference at all, is said in a line with its fellows
rather than given a row of its own: nothing is left out, and the rows left are the ones worth looking up. Held here so
the HTML page and the Markdown say them alike and a translation replaces them in one place.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol

from threetears.evals.analysis.report.luck_words import NO_WORSE
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA

__all__ = [
    "LEADS_BY_LUCK",
    "LEADS_LOW",
    "LEADS_REST",
    "ORDER_NOTE_DECIDED",
    "every_check_said",
    "PASS_CHECK_REACH",
    "PassGaps",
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
    "PASS_RULE_HEADER",
    "PASS_RULE_TITLE",
    "RANGE_HEADER",
    "RESULTS_SAID",
    "ROWS_SAID",
    "SAME_ARMS_NOTE",
    "SERVED_BY_HEADER",
    "SETTING_HEADER",
    "STORED_HEADER",
    "CALLED_HEADER",
    "CALLED_INTERVAL",
    "CALLED_LEAD",
    "CALLED_LEAD_DECIDED",
    "CALLED_LEVEL",
    "CALLED_LEVEL_HEADER",
    "CALLED_SAID",
    "CALLED_TITLE",
    "CALLED_WORDS",
    "TOOLS_HEADER",
    "UNTESTED_NOTE",
    "ZERO_NOTE",
    "counted",
    "listed",
    "ALSO_GRADED_ALIKE",
    "ALSO_GRADED_CHECK",
    "ALSO_GRADED_COUNT",
    "ALSO_GRADED_LEAD",
    "ALSO_GRADED_APART",
    "ALSO_GRADED_MISSING",
    "ALSO_GRADED_ON",
    "ALSO_GRADED_SAID",
    "ALSO_GRADED_TITLE",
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

#: The same where a campaign is decided on some of them.
ORDER_NOTE_DECIDED: Final = (
    "The pass rate comes first, then what else the campaign is decided on, then the leads, the least likely by luck first; "
    "measures with no luck figure come last."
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
#: The same of the comparisons a campaign is not decided on, by their number alone.
LEADS_BY_LUCK: Final = (
    "If the versions were identical, luck alone would give {expected} of these {compared} a luck of {edge} or less. In "
    "fact {found} {have} one."
)
ABOUT: Final = "about {count}"
FEWER_THAN_ONE: Final = "fewer than one"

#: An arm's comparisons in groups: what a reader asking which measures got better looks for.
IN_FAVOUR: Final = "In its favour"
AGAINST: Final = "Against it"
NO_DIRECTION: Final = "Different, with no better direction"
COULD_BE_CHANCE: Final = "Could be chance"
NOTHING_THERE: Final = "Nothing."
#: A lead's groups, by its number: those worth following up, then, folded, the rest.
LEADS_LOW: Final = "Luck of {edge} or less"
LEADS_REST: Final = "Luck over {edge}"

#: The head of the column that gives the range of real gaps the evidence leaves likely.
RANGE_HEADER: Final = "Likely range"

#: The fold saying what is called better or worse: its title, what a call takes, and its heads.
CALLED_TITLE: Final = "What is called better or worse"
CALLED_LEAD: Final = (
    "Automatic gates read these calls. They have to be right about all the comparisons at once and at every look, so they "
    "ask for more evidence than one comparison read alone. What is left uncalled may still be real: the luck figure above "
    "says how likely."
)
#: The same where a campaign's own figure calls them: that figure allows for the rest already.
CALLED_LEAD_DECIDED: Final = (
    f"Automatic gates read these calls. A gap is called at a luck of {FixedForms().share(SIGNIFICANCE_ALPHA).text} or less, "
    "which already allows for every comparison the campaign is decided on and every look."
)
CALLED_SAID: Final = "{called} of {tested} called"
CALLED_LEVEL: Final = "The intervals' confidence is {level}."
CALLED_INTERVAL: Final = "Interval it is called on"
CALLED_LEVEL_HEADER: Final = "Its confidence"
CALLED_HEADER: Final = "Called"
CALLED_WORDS: Final[dict[str, str]] = {
    "improved": "Better",
    "regressed": "Worse",
    "equivalent": NO_WORSE.capitalize(),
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
_PASS_FINISHED: Final = "the arm answered, and all of these hold."
#: What of a declared pass was not read on every trial: a check about some cases only, one never read at all, how far each
#: arm was read on one it was read on less than it should be, and the trials left out of each arm's pass rate for it.
_PASS_NONE_READ: Final = "the arm answered, and holds every check its pass is made of."
_PASS_SOME_CASES: Final = "{name}, on the {cases} that {have} it"
#: What the scoreboard says beside its counts of a declared check that applied to some cases only.
PASS_CHECK_REACH: Final = (
    "The pass rate reads {name} on {cases}: the rest held no reading of it on any arm, so a trial there passes "
    "without it."
)
_PASS_NEVER_READ: Final = "Never read on any trial: {names}."
_PASS_NOT_READ_ON: Final = "Read on fewer trials than it applies to: {checks}."
_PASS_UNREAD: Final = "Trials missing a check their pass needs, which no pass rate counts: {arms}."
_PASS_CHECKED: Final = "Code checks: {names}."
_PASS_NOT: Final = "Must not be true: {names}."
_PASS_MUST: Final = "Must be true: {names}."
_PASS_JUDGED: Final = "The judge says yes to each of: {names}."
_PASS_SCORED: Final = "The judge scores at least {threshold} out of 5 on each of: {names}."
_PASS_APART: Final = "Judged too, but never fails a trial: {names}."
#: Where the aspect declares the checks its pass is made of: what else was graded, and what the trials came to with every
#: check counted, after the line that says the pass was chosen late, where it was.
_PASS_OUTSIDE: Final = "Graded too, but never part of a pass: {names}."
_PASS_GUARDRAILS: Final = "Guardrails, each decided on its own: {names}."
_PASS_LATE: Final = "This pass was chosen after the results."
_EVERY_CHECK_SAID: Final = "Passed with every check counted: {arms}."
_EVERY_CHECK_ARM: Final = "{arm}, {passed} of {usable}"
_PASS_NOTHING: Final = "the arm answered. Nothing else was set that could fail it."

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
#: The same where it was graded and the arm's results there are more than one answering model's or definition's.
ALSO_GRADED_APART: Final = "results kept apart on {places}"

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


class _ReadOn(Protocol):
    """How far an arm was read on one check of the pass, in a bundle or a report's input."""

    @property
    def read(self) -> int: ...

    @property
    def trials(self) -> int: ...

    @property
    def cases(self) -> int: ...


class _PassRow(Protocol):
    """An arm's scoreboard row, in a bundle or a report's input."""

    @property
    def ran(self) -> int | None: ...

    @property
    def lost(self) -> Mapping[str, int]: ...

    @property
    def cases(self) -> int | None: ...

    @property
    def unread_pass_checks(self) -> Mapping[str, _ReadOn]: ...


@dataclass(frozen=True)
class PassGaps:
    """What of a declared pass was not read on every trial of an aspect's arms, in the page's names and counts.

    :ivar never: The checks no trial was read on.
    :ivar about: The checks about some cases only, by name, each as the rule says it.
    :ivar short: Each check an arm was read on over fewer trials than it applies to: check, trials read, trials, arm.
    :ivar lost: Each arm with trials left out of its pass rate for it: arm, those trials, the trials it ran.
    """

    never: tuple[str, ...] = ()
    about: Mapping[str, str] = field(default_factory=dict)
    short: tuple[tuple[str, str, str, str], ...] = ()
    lost: tuple[tuple[str, str, str], ...] = ()

    @classmethod
    def of(
        cls, rows: Sequence[tuple[str, _PassRow]], *, named: Callable[[str], str], count: Callable[[int], str]
    ) -> PassGaps:
        """The gaps an aspect's scoreboard rows hold.

        :param rows: Each arm's name and row, in the page's order.
        :param named: What the page calls a check, by its key.
        :param count: How the page prints a count.
        :return: The gaps; none where every check was read on every trial, or the aspect declares no pass checks.
        """
        reads = {key: [row.unread_pass_checks.get(key) for _, row in rows] for _, row in rows for key in row.unread_pass_checks}
        about = {}
        for key, held in reads.items():
            ran = [row.cases if on is None else on.cases for on, (_, row) in zip(held, rows, strict=True)]
            if any(on is not None and on.cases != row.cases for on, (_, row) in zip(held, rows, strict=True)) and any(ran):
                name, several = named(key), set(ran) != {1}
                cases = "cases" if several else "case"
                if len(set(ran)) == 1 and ran[0] is not None:
                    cases = f"{count(ran[0])} {cases}"
                about[name] = _PASS_SOME_CASES.format(name=name, cases=cases, have="have" if several else "has")
        return cls(
            never=tuple(named(key) for key, held in reads.items() if not any(on is None or on.trials for on in held)),
            about=about,
            short=tuple(
                (named(key), count(on.read), count(on.trials), arm)
                for key, held in reads.items()
                for on, (arm, _) in zip(held, rows, strict=True)
                if on is not None and on.read < on.trials
            ),
            lost=tuple(
                (arm, count(unread), count(row.ran) if row.ran is not None else "–")
                for arm, row in rows
                if (unread := row.lost.get("pass_unread", 0))
            ),
        )

    def said(self) -> list[str]:
        """The gaps as the rule says them, after what a pass is made of.

        :return: The sentences; what is about some cases only is said beside each check's name.
        """
        said = [_PASS_NEVER_READ.format(names="; ".join(self.never))] if self.never else []
        if self.short:
            on = "; ".join(f"{name}, {read} of {trials} on {arm}" for name, read, trials, arm in self.short)
            said.append(_PASS_NOT_READ_ON.format(checks=on))
        if self.lost:
            arms = "; ".join(_EVERY_CHECK_ARM.format(arm=arm, passed=lost, usable=ran) for arm, lost, ran in self.lost)
            said.append(_PASS_UNREAD.format(arms=arms))
        return said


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
    gaps: PassGaps = PassGaps(),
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
    :param gaps: What of a declared pass was not read on every trial.
    :return: The sentences.
    """
    held = [
        part.format(names="; ".join(gaps.about.get(name, name) for name in names), threshold=threshold)
        for part, names in (
            (_PASS_CHECKED, checks),
            (_PASS_MUST, must),
            (_PASS_NOT, never),
            (_PASS_JUDGED, judged),
            (_PASS_SCORED, scored),
        )
        if names
    ]
    apart = [
        part.format(names="; ".join(names))
        for part, names in ((_PASS_OUTSIDE, outside), (_PASS_APART, boundary), (_PASS_GUARDRAILS, guardrails))
        if names
    ]
    opens = _PASS_FINISHED if held else _PASS_NONE_READ if gaps.never else _PASS_NOTHING
    return " ".join([opens, *held, *gaps.said(), *apart])


def every_check_said(counts: Sequence[tuple[str, str, str]], *, late: bool) -> str:
    """What each arm's trials came to with every check counted, said wherever an aspect declares what its pass is made
    of, and that the pass was chosen after the results, where it was.

    :param counts: Each arm's name, the trials that held every check and the trials every check decided, as the page
        prints them.
    :param late: Whether the pass was declared after the aspect's first result.
    :return: The sentences; empty with neither to say.
    """
    arms = "; ".join(_EVERY_CHECK_ARM.format(arm=arm, passed=passed, usable=usable) for arm, passed, usable in counts)
    said = [_EVERY_CHECK_SAID.format(arms=arms)] if counts else []
    return " ".join([*([_PASS_LATE] if late else []), *said])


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
