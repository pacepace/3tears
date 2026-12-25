"""The words code writes on a page that has no prose for them, one template each.

A report document's page and the analyst's blocks write their frame from here: the confidence's three forms, the
options table's column heads, the arms key's eyebrow and takeaway, an example card's missing reason, the captions a
chart needs, the explore table and the Full results tables' titles, heads and status words. Held here so a
translation replaces them in one place.
"""

from __future__ import annotations

from typing import Literal

from threetears.evals.analysis.report.luck_words import LUCK_HEADER, SO_HEADER, UNDECIDED, luck_band

__all__ = [
    "ZERO_TEMPLATE",
    "ZERO_LEVEL_TEMPLATE",
    "ZERO_FIRST_LEVELS",
    "ZERO_STARTS",
    "ZERO_STARTS_CROSS",
    "GROUP_LEVEL_TEMPLATE",
    "FROM_LEVEL_TEMPLATE",
    "LEVEL_COUNT_TEMPLATE",
    "TRIALS_COUNT_TEMPLATE",
    "GRADED_COUNT_TEMPLATE",
    "CASES_MEAN_TEMPLATE",
    "OPEN_MARKS_NOTE",
    "MARGIN_BAND_TEMPLATE",
    "FAMILY_LEVEL_TEMPLATE",
    "CALLS_HELD",
    "LEADS_HELD",
    "PLAN_LEVEL_TEMPLATE",
    "PLAN_PAST_CLAUSE",
    "PLAN_SIZED_CLAUSE",
    "PLAN_UNCOUNTED_CLAUSE",
    "ONE_LOOK_LEVEL_TEMPLATE",
    "ONE_LOOK_PAST_CLAUSE",
    "UNPLANNED_LEVEL_TEMPLATE",
    "UNPLANNED_UNCOUNTED_CLAUSE",
    "UNTIMED_CLAUSE",
    "AT_EACH_LOOK",
    "PLANNED_ALPHA_TEMPLATE",
    "UNSHOWN_PLAN_LEVEL",
    "UNSHOWN_LOOKS_LEVEL",
    "BETTER_WORDS",
    "CASES_WORD",
    "COMPUTED_REPEATS_NOTE",
    "PAIRED_BASIS_TEMPLATE",
    "PAIRED_CASES",
    "SETTLE_FLOOR_TEMPLATE",
    "SETTLE_MARGIN_TEMPLATE",
    "SETTLE_EACH",
    "SETTLE_NO_SIZE",
    "SETTLE_ON_THE_LINE",
    "COMPARE_NARROW_NOTE",
    "COMPARE_NESTED_TEMPLATE",
    "COMPARE_STATED_COUNT",
    "COMPARE_UNSTATED_COUNT",
    "SETTLE_NOTE",
    "BAR_WORD",
    "BAR_STRIP_NOTE",
    "OVERALL_WORD",
    "LEVER_CROSS_GROUP",
    "LEVER_CROSS_TEMPLATE",
    "LEVER_EFFECT_GROUP",
    "LEVER_MOVE_TEMPLATE",
    "LEVERS_NOTE",
    "LEVERS_INTERACTION_NOTE",
    "LEVERS_READ_NOTE",
    "COMPARE_NOTE",
    "BASIS_NOTE",
    "APPENDIX_TITLE",
    "ALL_PRICED_TEMPLATE",
    "AT_LEAST_COUNT_TEMPLATE",
    "ARM_HEADERS",
    "ASPECT_HEADER_TEMPLATE",
    "ASPECTS_TABLE_ORDER",
    "ARM_ROLE_WORDS",
    "REFERENCE_ROLE_WORD",
    "ARMS_EYEBROW",
    "ARMS_TAKEAWAY",
    "ASPECT_MEASURE_TEMPLATE",
    "COMPUTED_NOTE",
    "CONTRAST_VERDICT_WORDS",
    "EXPECTED_TERM",
    "EXPLORE_HEADERS",
    "EXPLORE_TITLE",
    "FULL_RESULTS_HEADERS",
    "FULL_RESULTS_TITLES",
    "GATE_UNKNOWN",
    "GATE_WORDS",
    "HUMAN_PREF_NOTE",
    "INPUT_TERM",
    "LEVER_NOTE",
    "LINE_TEMPLATES",
    "CRITERION_LINE_TEMPLATE",
    "CRITERION_LINE_WHERE",
    "MISSING_TEMPLATE",
    "NO_FIGURE",
    "NOT_RECORDED",
    "NOT_RUN",
    "SHARED_CASES",
    "NO_REASON",
    "OVERALL",
    "PASSES_TEMPLATE",
    "PRICED_HEADER",
    "REFERENCE_TEMPLATE",
    "REPEAT_TEMPLATE",
    "RECOMMENDED_MARK",
    "UPLIFT_NOT_COMPARABLE",
    "MONEY_DRAWN_NOTE",
    "MONEY_UNIT",
    "RUN_TEMPLATE",
    "SYNTHETIC",
    "STATISTIC_NOTE",
    "UNCORRECTED_NOTE",
    "GATE_HEADERS",
    "GATE_LINE_WORDS",
    "GATE_PLACE_WORDS",
    "CROSS_CUTTING_FLAG",
    "FLOOR_ON_TEMPLATE",
    "FLOOR_READS_TEMPLATE",
    "FLOOR_REASON_TEMPLATE",
    "FLOOR_WORDS",
    "LOG_AXIS_NOTE",
    "NO_READING",
    "NOT_GATED",
    "PASSES_EVERY_GATE",
    "PICK_LABEL",
    "REGION_LABEL",
    "TASK_DETAIL_TEMPLATE",
    "TASK_SHARE_TEMPLATE",
    "EVERY_COMPARISON",
    "LUCK_REASON",
    "MARGIN_READ_ON",
    "LUCK_TAGGED",
    "LUCK_TIP",
    "NO_LUCK_FOR_ANY",
    "NO_LUCK_NOTE",
    "STRICT_INTERVAL_NOTE",
    "CALLED_INTERVAL_NOTE",
    "SHARED_CHANGES_NOTE",
    "LUCK_WITHHELD_NOTE",
    "LUCK_WITHHELD_NOTES",
    "NO_RANGE_NOTE",
    "explains_strict_intervals",
    "cases_counted",
    "change_words",
    "luck_status",
    "reading_words",
    "FLOOR_STRIP_NOTE",
    "MISSES_TEMPLATE",
    "LOG_X_NOTE",
    "RANGE_TEMPLATE",
    "P95_TEMPLATE",
    "NO_MEDIAN_TEMPLATE",
    "CASES_TEMPLATE",
    "BELOW_TEMPLATE",
    "DIFFERENCE_NOTE",
    "POINTS_WORDS",
    "UNIT_WORDS",
    "CONFUSION_NOTE",
    "PRICE_OPEN_NOTE",
    "PRICE_STEP_NOTES",
    "PRICE_STEP_TEMPLATE",
    "TABLE_HEADERS",
    "GAP_SHARE_TEMPLATE",
    "SET_RATE_NOTE",
    "UNPRICED_SOURCES_NOTE",
    "COST_HEADER",
    "INTERVAL_HEADER",
    "CELL_TEMPLATE",
    "TABLE_ORDER",
]

#: What a cell says for an arm that ran no trial on its aspect: nothing of it is missing or unpriced there.
NOT_RUN = "not run"

#: Beside figures read over the cases both arms ran, in place of the arms' own.
SHARED_CASES = "over the {cases} both ran"

#: The same as a change chart's caption, where its rows' levels differ, so its zero line can state none.
SHARED_CHANGES_NOTE = "Each change is over the cases both arms ran."

#: The mark beside an arm's role in the arms key where the document recommends it.
RECOMMENDED_MARK = "recommended"

#: The cost column's head, wherever a table states the page's one cost: what it is per, as the input states it
#: (:func:`~threetears.evals.analysis.report.cost_unit.per_count`, ``per 1,000 conversations``).
COST_HEADER = "Cost {per}"

#: A column of one aspect's figures, where a table lays out more than one aspect: the aspect's name, then what the
#: column holds (``Speed pass rate``, ``Speed cost per 1,000 replies``).
ASPECT_HEADER_TEMPLATE = "{aspect} {header}"

#: The by-measure table's row order where it lays out more than one aspect.
ASPECTS_TABLE_ORDER = "by aspect in the campaign's aspect order, then in the campaign's arm order"

#: A count out of a total, as a cell's marker reads it: passes over usable trials, usable trials over those run.
PASSES_TEMPLATE = "{passed} of {usable}"

#: The arms table's column saying what priced each arm's cost: its price sources, and who served its calls beside them.
PRICED_HEADER = "Priced by"

#: An arm's priced share of the calls its cost counts, beside its cost: all of them, or how many of how many. A partly
#: priced arm says the second in place of its cost, which would be a smaller total read as whole.
ALL_PRICED_TEMPLATE = "all {calls} calls priced"

#: A count of an arm's calls some of its trials counted none of (``calls.unanswered.<arm>.uncounted``): a lower bound,
#: as the unanswered keys' own rule reads it, never a whole count.
AT_LEAST_COUNT_TEMPLATE = "at least {count}"

#: Code's line under a chart whose money is drawn per more of what it counts than its figures state: money per reply
#: drawn per 1,000 replies, a price per 1,000 drawn per 1,000,000 where cents say too little of one (#993).
MONEY_DRAWN_NOTE = "{name}, in dollars."

#: The same as a chart's unit, where everything it draws is in one: printed once in its head.
MONEY_UNIT = "$ {per}"

#: The uplift beside an arm's cost where the control's cost counts only part of its calls: no ratio to a smaller total.
UPLIFT_NOT_COMPARABLE = "no uplift: the control has {share}"

#: An arm's role, as the arms key and the options table's control row say it.
ARM_ROLE_WORDS: dict[str, str] = {"control": "Control", "challenger": "Candidate"}

#: The role cell of an exploratory campaign's reference arm: a candidate nothing is tested against, named as the
#: baseline its page reads the others beside.
REFERENCE_ROLE_WORD = "Reference"

#: The arms key's column heads.
ARM_HEADERS: dict[str, str] = {
    "arm": "Arm",
    "role": "Role",
    "settings": "Configuration",
    "served_model": "Served model",
    "reasoning": "Share of output spent reasoning",
    "usable": "Trials usable",
}

#: GENERATOR §3: an arm's status against the gates, as its pill says it.
GATE_WORDS: dict[str, str] = {"pass": "Passes", "borderline": "Borderline", "fail": "Fails"}

#: The arms key's eyebrow (GENERATOR §2.8): the plan writes no prose for it.
ARMS_EYEBROW = "The arms"

#: The arms key's one-line takeaway, in code's words.
ARMS_TAKEAWAY = "Each arm's full configuration, once."

#: Each Full results table's title, by the plan's name for it (GENERATOR §2.11); ``tasks`` is the strata table's
#: second part, where the input holds tasks.
FULL_RESULTS_TITLES: dict[str, str] = {
    "arms_by_measure": "Every arm by measure",
    "contrasts": "The comparisons the question was decided on",
    "strata": "Every stratum",
    "tasks": "Every task",
    "gate_matrix_full": "Every gate, wherever it is read",
    "configs": "Every arm's configuration",
    "cells": "Every cell",
}

#: The Full results tables' column heads (an arm's column is headed by its name, a measure's by its reader name, a
#: factor's by its name).
FULL_RESULTS_HEADERS: dict[str, str] = {
    "arm": "Arm",
    "pass_rate": "Pass rate",
    "measure": "Measure",
    "aspect": "Aspect",
    "change": "Change",
    "interval": "Interval",
    "level": "Level",
    "p_adjusted": "Adjusted p",
    "verdict": "Verdict",
    "confounds": "Confounds",
    "stratum": "Stratum",
    "task": "Task",
    "cell": "Cell",
    "cases": "Cases",
    "where": "Where",
    "criterion": "Criterion",
    "line": "Line",
}

#: A corrected comparison's verdict as its pill says it, by the pipeline's verdict.
CONTRAST_VERDICT_WORDS: dict[str, str] = {
    "improved": "Improved",
    "regressed": "Regressed",
    "equivalent": "Equivalent",
    # A comparison that holds a luck figure says its verdict by it; this is one that holds none.
    "not_separated": UNDECIDED.capitalize(),
    "untested": "Untested",
}

#: A contrast's measure, as a table or change chart names it where the measure's selected contrasts sit on more than one
#: aspect: each is told apart by the aspect it was read on.
ASPECT_MEASURE_TEMPLATE = "{measure}, on {aspect}"

#: Where a criterion read on an arm's overall figure is read, in the gate matrix's Where column.
OVERALL = "Overall"

#: A criterion's line, by its direction.
LINE_TEMPLATES: dict[str, str] = {"higher_is_better": "at least {line}", "lower_is_better": "at most {line}"}

#: A declared criterion's line as a chart labels it: its reader name and its kind (gate, floor, bar, guardrail), the
#: side that passes (:data:`LINE_TEMPLATES`), and, where it reads its figure elsewhere than the chart does, where
#: (:data:`CRITERION_LINE_WHERE`): an overall gate drawn in each task's panel is the overall line, not a task's.
CRITERION_LINE_TEMPLATE = "{name} {kind}, {side}{where}"
CRITERION_LINE_WHERE = {
    "overall": " overall",
    "each_task": " in each task",
    "task": " in {task}",
    "cell": " in each cell",
}

#: What a gate matrix cell says beside its status where the input holds no figure there.
NO_FIGURE = "no figure"

#: What a Full results dash says beside it where the arm recorded nothing on a figure another arm has (no delivery to
#: count items of): a dash that carries its reason, never read as a zero, and worded so it cannot read as "no items".
NOT_RECORDED = "not recorded"

#: A full gate grid's cell where the input holds no figure: unknown, never a fail, as the page reads it everywhere else.
GATE_UNKNOWN = "Unknown"

#: The explore part's flip table: its title (a screen reader and Markdown are given it) and its heads.
EXPLORE_TITLE = "Where each reading flips"
EXPLORE_HEADERS: dict[str, str] = {
    "arm": "Arm",
    "aspect": "Aspect",
    "flip": "Holds at any margin above",
    "declared": "At the declared margin",
}

#: The closed appendix's title: the evidence record a page built from a plan keeps below Method.
APPENDIX_TITLE = "Evidence record"

#: The masthead's mark on a page of made-up data (GENERATOR §2.1).
SYNTHETIC = "Synthetic example data"

#: The masthead's run date.
RUN_TEMPLATE = "Run {date}"

#: An example card whose trial has no judge reason.
NO_REASON = "No judge reason recorded."

#: An example card's terms for what the case gave and what it expected.
INPUT_TERM = "Input"
EXPECTED_TERM = "Expected"

#: An example card's repeat.
REPEAT_TEMPLATE = "repeat {repeat}"

#: A chart's caption naming each comparison its query asks for that the input does not hold (GENERATOR §2: never
#: fill it in).
MISSING_TEMPLATE = "Not in the evidence: {missing}."

#: What a change chart's zero line is: no change against what every row is compared with, named as a chart row names
#: it, with that reference's level where every row shares one (``85.3%, 765 of 897 trials``).
ZERO_TEMPLATE = "no change vs {reference}"
ZERO_LEVEL_TEMPLATE = "no change vs {reference} ({level})"
#: Zero on a chart of lever effects: each level against its factor's first, or each move against where it starts,
#: and, where it draws interactions, two moves whose effects agree.
ZERO_FIRST_LEVELS = "no change vs each factor's first level"
ZERO_STARTS = "no change from each move's start"
ZERO_STARTS_CROSS = "no change from each move's start, or between the moves"

#: Where every row of a group shares one reference level and the groups differ, the group's head carries it.
GROUP_LEVEL_TEMPLATE = "{group} · {reference} {level}"
#: Where a chart's rows each have their own reference level, each change's note carries its own.
FROM_LEVEL_TEMPLATE = "{change} from {level}"
#: A reference level and what it counts: a pass rate's passes of its trials, a figure's mean of its cases, as the scorecard says it.
LEVEL_COUNT_TEMPLATE = "{level}, {count}"
TRIALS_COUNT_TEMPLATE = "{passed} of {trials} trials"
#: The same count where some of the arm's trials were not graded: over the graded ones, with the rest beside it.
GRADED_COUNT_TEMPLATE = "{passed} of {trials} graded trials, {ungraded} not graded"
CASES_MEAN_TEMPLATE = "mean of {cases} cases"

#: A change chart drawn as dots where some row carries no interval: its open mark says so.
OPEN_MARKS_NOTE = "Open marks: no interval."

#: A forest's margin line, and what its shaded band means.
MARGIN_BAND_TEMPLATE = "{line}; shaded: no worse than the margin"

#: An interval's level where its family is corrected together: the joint guarantee the family's intervals hold at, in
#: plain words, as a chart's head and a table both print it (``95% (adjusted for 16 comparisons)``; a chart's head reads
#: ``95% intervals (adjusted for 16 comparisons)``). The intervals a campaign's calls are made on hold at no level together,
#: so there it is each one's own that stands first (``99.69% (adjusted for 16 comparisons)``).
FAMILY_LEVEL_TEMPLATE = "{joint} (adjusted for {size} comparisons)"

#: What a level is held of, where a family is called better or worse: its calls together, never its intervals, each of
#: which holds at its own level alone.
CALLS_HELD = "the calls of better and worse are held to together"
#: The same of a family of leads, none of which is called: each one's interval, alone.
LEADS_HELD = "each lead's interval is read to hold"

#: What a page states in place of a plan's level not shown held (``vocabulary.plan_condition``): the level, what is held at
#: it (:data:`CALLS_HELD`, :data:`LEADS_HELD`), the plan, and one clause saying why it is not shown, naming the readings
#: behind it. No clause says the level holds for a reading.
PLAN_LEVEL_TEMPLATE = "{level} is the level {held} over the {planned} looks the design plans{clause}."
#: Within the plan, a test not shown to keep the level where a look's cases were sized from an earlier reading
#: (:func:`~threetears.evals.analysis.significance.plan_kept`).
PLAN_SIZED_CLAUSE = (
    "; it holds where each look's cases were fixed before its results, and is not shown where a look's cases were "
    "sized from an earlier reading, which is not shown to keep it for {readings}"
)
#: More looks were taken than the plan allows; ``taken`` is the most looks any one contrast had (``Looks.taken``).
PLAN_PAST_CLAUSE = "; the most looks any contrast behind {readings} had is {taken}, past the plan, so it is not shown"
#: The count of looks is a lower one, or looks were not recorded: more than planned may have been taken.
PLAN_UNCOUNTED_CLAUSE = (
    "; not every look behind {readings} was counted, so more than planned may have been taken, and it is not shown"
)
#: The same where the design plans one look and no second.
ONE_LOOK_LEVEL_TEMPLATE = "{level} is the level {held} at the one look planned{clause}."
#: Read more than once with one look planned.
ONE_LOOK_PAST_CLAUSE = (
    "; the most looks any contrast behind {readings} had is {taken}, and the design plans no second one, so it is not "
    "shown to hold over them"
)
#: The same where the design plans no number of looks, so each look pays for the ones before it.
UNPLANNED_LEVEL_TEMPLATE = "{level} is the level {held} over every look taken{clause}."
#: Under no plan, the count of looks is a lower one or was not recorded, so a look may have paid for too few.
UNPLANNED_UNCOUNTED_CLAUSE = (
    "; not every look behind {readings} was counted, so more may have been taken than were paid for, and it is not shown"
)
#: When some comparison was added is not recorded (``VersionsCounted.untimed``), so what those before it were read against
#: is not known.
UNTIMED_CLAUSE = "; when each comparison behind {readings} was added is not recorded, so it is not shown"
#: What a figure key's level is said with where the comparison was read more than its plan allows, or is not shown to
#: keep it (``vocabulary.at_each_look``): each look's interval holds at it, and nothing says they do together.
AT_EACH_LOOK = " at each look"
#: The same for a family's alpha under a plan, which is the plan's over all its looks.
PLANNED_ALPHA_TEMPLATE = " over the {planned} looks planned, which is not shown to hold"
#: A written page's interval head and level cell where the level is not shown to hold over the looks taken
#: (``interval_level``): no level, since each interval's own holds no better over several looks; the caveat on looks
#: says why.
UNSHOWN_PLAN_LEVEL = "multiplicity-corrected"
#: The same for an interval nothing corrects (a family of one with no plan): whose it is, and still no level.
UNSHOWN_LOOKS_LEVEL = "each look's own"

#: The words under a change chart's two ends, the left end's first, by whether higher is better.
BETTER_WORDS: dict[bool, tuple[str, str]] = {True: ("worse", "better"), False: ("better", "worse")}

#: A reference line's label: its kind and where it sits.
REFERENCE_TEMPLATE = "{kind} {value}"

#: A chart of per-slice or per-level changes code computed from point figures (GENERATOR §5.2: descriptive, not the
#: pipeline's tests).
UNCORRECTED_NOTE = (
    "Changes computed from each arm's figures, uncorrected. Bold rows clear zero at 95% before any correction; read "
    "them as leads."
)

#: A chart of lever effects (GENERATOR §1, shape B): code's averages, not the pipeline's tests.
LEVER_NOTE = (
    "Each level against its factor's first level, averaged over every combination of the other factors that ran "
    "both: descriptive, uncorrected."
)

#: A bar's line, as its label names it, and what a strip of bar reads says.
BAR_WORD = "bar"
BAR_STRIP_NOTE = "Each dot is the arm's value, with the interval its bar was read on; a hollow dot misses its bar."

#: A settle chart's caption: what its bars are (:data:`SETTLE_EACH`). A settle table carries none: its columns are
#: the sizes, each named by its header.
SETTLE_NOTE = (
    "{each} how often a fresh run of today's size would read the figure on the other side of its line, if the "
    "truth is today's estimate ({level}); it plans a run and tests nothing."
)
SETTLE_EACH = "Each bar is"

#: What a settle row against an aspect's margin, or a floor, is settled against.
SETTLE_MARGIN_TEMPLATE = "the margin on {aspect}"
SETTLE_FLOOR_TEMPLATE = "the floor {floor} on {aspect}"

#: A compare chart's caption: whose difference each row is, and on what.
COMPARE_NOTE = "Each row is {first} less {second} on {measure}, overall and in each place both hold it."

#: What a compare chart or table says where an interval may be too narrow, as a may: each arm that ran more trials
#: than cases, by its trials and cases (:data:`COMPARE_NESTED_TEMPLATE`), joined by semicolons; then what the input
#: says the intervals count, only where it says (:data:`COMPARE_STATED_COUNT`, :data:`COMPARE_UNSTATED_COUNT`).
COMPARE_NARROW_NOTE = (
    "{nested} ran more trials than cases, and trials of one case are not independent: an interval here may be too "
    "narrow if these intervals count trials nested in cases.{counted}"
)
COMPARE_NESTED_TEMPLATE = "{arm} ({trials} trials of {cases} cases)"
#: Where the input states what an arm's spread counts, on a row that may be too narrow: each unit it names.
COMPARE_STATED_COUNT = " The input states what an unpaired interval's arms count: {units}."
#: Where a paired row may be too narrow: its contrast states no count, so no unit.
COMPARE_UNSTATED_COUNT = (
    " A paired interval's unit is unstated: the input does not say whether it counts cases or trials."
)

#: What a settle table's size reads on a row whose estimate sits exactly on its line: no size settles it there.
SETTLE_NO_SIZE = "none settles it at today's estimate"
#: What a settle chart or table says of such a row: why no size does, and what a run could be sized for. The tool call
#: that sizes one is the analyst's to read (``settle_cases``' ``what_would``), never a page's reader's.
SETTLE_ON_THE_LINE = (
    "Where today's estimate sits exactly on its line, no size settles it: a rerun of any size centred there reads "
    "either side alike. A rerun can be sized only for a result some way off the line."
)

#: How a compare chart's intervals were read, in the analysis's own words.
BASIS_NOTE = "The interval is {basis}."

#: How a compare row's interval reads where a contrast pairs the two arms: how its test read the cases (``paired``,
#: one of :data:`PAIRED_CASES`), in reader names, then whether it is corrected as the contrast's family says
#: (``corrected``: :func:`~threetears.evals.analysis.report.figure_keys.correction_words`), never asserted.
PAIRED_BASIS_TEMPLATE = (
    "{paired}: the contrast of {arm} against the control on {measure}, its own interval, {corrected}"
)

#: How a paired row's contrast read its cases, as the contrast states them: paired over its cases, unpaired over each
#: side's, or, where it states no count, paired alone (its unit unstated, which the narrow note says where it matters).
PAIRED_CASES = {
    "paired": "paired over {cases} cases",
    "unpaired": "unpaired, over {cases} cases of {arm} and {control_cases} of the control",
    "unstated": "paired",
}

#: What a settle table's sizes count on a repeated design: the distinct cases.
CASES_WORD = "cases"

#: What a compare row overall is called, beside the slices' names.
OVERALL_WORD = "Overall"

#: A lever chart's caption: what an effect is, and, where the chart draws any, what an interaction is
#: (:data:`LEVERS_INTERACTION_NOTE` after it), then how both are read.
LEVERS_NOTE = "Each effect is one setting moved between two arms that differ in it alone, on {measure}{interactions}."
LEVERS_INTERACTION_NOTE = (
    "; each interaction is the same move's effect in one context less its effect in another, the two contexts "
    "differing in one other setting"
)
LEVERS_READ_NOTE = "Descriptive: read as two arms' own spreads, never a test."

#: A lever effect's label (the arm it moves from, and the value it moves to), and the group effects sit under.
LEVER_MOVE_TEMPLATE = "{start} → {value}"
LEVER_EFFECT_GROUP = "{setting}"

#: An interaction's label: the second move's effect less the first's, each move as an effect's label names it (the
#: arm it starts from, and the value it moves to), so two interactions read apart wherever their moves do.
LEVER_CROSS_TEMPLATE = "({second}) less ({first})"
LEVER_CROSS_GROUP = "{setting} effect, across {across}"

#: A chart whose intervals code computed from each rate's binomial spread, where its figures state none.
COMPUTED_NOTE = (
    "Each interval is computed here from the rate's binomial spread, by the normal approximation, held to 0 to 100%. "
    "A rate of none or all has none."
)

#: Beside it, where a case ran more than once: what count the spread was read on.
COMPUTED_REPEATS_NOTE = (
    "Where a case ran more than once, the interval is read on the distinct cases, each counted once: the widest "
    "spread its repeats allow."
)

#: A chart of blind human preference, about the no-preference point.
HUMAN_PREF_NOTE = "The share of {n} blind ratings preferring {control} over {arm}; 50% is no preference."

#: A chart whose figures have no mean, drawn at a percentile instead.
STATISTIC_NOTE = "Each bar is the arm's {statistic}."

#: GENERATOR §3: which way a change with no luck figure reads, by the direction of the change, never by the margin. An
#: interval across zero is undecided, which the chart's caption says no luck figure is held for (:data:`NO_LUCK_NOTE`).
_CHANGE_WORDS: dict[str, str] = {"worse": "worse", "better": "better", "": UNDECIDED}


def cases_counted(count: int | None, spelled: str) -> str:
    """Cases as a page counts them.

    :param count: How many; None where the input does not say.
    :param spelled: The count as the page prints it.
    :return: ``1 case``, ``20 cases``, or ``cases``.
    """
    if count is None:
        return "cases"
    return f"{spelled} {'case' if count == 1 else 'cases'}"


def change_words(direction: str) -> str:
    """The direction of a change with no luck figure, as a chart note says it (GENERATOR §3): ``worse``, ``better``, or
    ``undecided``.

    :param direction: ``worse``, ``better``, or empty where the interval crosses zero.
    :return: The words.
    """
    return _CHANGE_WORDS[direction]


_MARGIN_WORDS: dict[bool, str] = {True: "within margin", False: "outside margin"}


def reading_words(said: str, within: bool | None) -> str:
    """A reading's status as its pill says it: what its change comes to, then whether it is within the margin, where one
    is declared (``Likely worse, within margin``).

    :param said: What the change comes to (:func:`~threetears.evals.analysis.report.luck_words.luck_verdict`), or,
        with no luck figure, its direction (:func:`change_words`).
    :param within: Whether the reading is within its margin; None where no margin is declared.
    :return: The words.
    """
    opened = said[:1].upper() + said[1:]
    return opened if within is None else f"{opened}, {_MARGIN_WORDS[within]}"


def luck_status(
    luck: float, better: bool | None, *, coloured: bool = True
) -> Literal["good", "warn", "bad", "neutral"]:
    """The status a verdict's pill is drawn in, by its luck's band and its direction: a clear change in its direction's
    colour; a likely loss as a warning; everything else quiet, a likely gain included, since a gain drawn as settled is
    the costlier mistake. The words beside the colour say which.

    :param luck: How often luck alone would give the change, 0 to 1.
    :param better: Whether the change is in the arm's favour; None where the measure has no better direction.
    :param coloured: Whether a colour may say it (``ChangeLuck.coloured``): nothing is called on a lead or a gap not shown.
    :return: ``good``, ``warn``, ``bad`` or ``neutral``.
    """
    band = luck_band(luck)
    if better is None or band == "chance" or not coloured:
        return "neutral"
    if band == "clear":
        return "good" if better else "bad"
    return "neutral" if better else "warn"


#: What a caption about a chart's strict intervals opens on.
_STRICT_OPENING = "The lines are a stricter test's"
#: What one about the intervals each change is called on opens on.
_CALLED_OPENING = "Each line is the interval its change is called better or worse on"

#: The caption under a change chart that draws a margin, a floor or a budget beside its rows' luck: its lines are the
#: intervals the ``line`` is read on, the bounded test's, which reach zero where luck is unlikely for what they do not
#: assume. Every other change chart draws its likely ranges, which agree with the luck by construction and need no
#: caption.
STRICT_INTERVAL_NOTE = (
    _STRICT_OPENING + ", which the {line} is read on. It assumes nothing about how results vary, so they can reach zero "
    "where luck is unlikely."
)
#: The caption under one with no such line whose rows are read several ways, so it draws the intervals the engine calls
#: a change on: they reach zero where luck is unlikely for the comparisons (``every``, :data:`EVERY_COMPARISON`, where
#: its family corrects some) and looks they allow for.
CALLED_INTERVAL_NOTE = _CALLED_OPENING + ". It allows for {every}every look taken, so it can reach zero where luck is unlikely."
EVERY_COMPARISON = "all {n} comparisons and "


def explains_strict_intervals(note: str) -> bool:
    """Whether a caption is one saying what an interval that is no likely range is, beside a luck figure
    (:data:`STRICT_INTERVAL_NOTE` and :data:`CALLED_INTERVAL_NOTE`, however filled): it explains the page's marks, not one
    chart's figures, so a page says it once.

    :param note: A caption.
    :return: Whether it is that one.
    """
    return note.startswith((_STRICT_OPENING, _CALLED_OPENING))


#: A change with its luck's short tag, as a narrow chart's row ends.
LUCK_TAGGED = "{change} ({tag})"

#: A change's tooltip line where the input holds its luck, ``{said}`` the figure in words and ``{so}`` what it comes to.
LUCK_TIP = "Luck alone would do this {said}: {so}"

#: The same figure as a line of a readings cell, under its change.
LUCK_REASON = "Luck alone would do this {said}"

#: The stricter interval a readings cell's margin is decided on, beside the likely range its change is said with.
MARGIN_READ_ON = "The margin is read on {interval}"

#: The caption under a chart or table of changes where none of its rows, or only some, hold a luck figure.
NO_LUCK_NOTE = "No luck figure is held for {which}."
NO_LUCK_FOR_ANY = "these changes"

#: The same where the arms were compared case by case and the figure was withheld (:func:`~threetears.evals.analysis.
#: luck.luck_misled`): the reader is told why, since it is the run's design and a rerun can mend it.
LUCK_WITHHELD_NOTE = "No luck figure for {which}: the two ran different numbers of repeats."

#: The same by why it was withheld (``Contrast.luck_withheld``).
LUCK_WITHHELD_NOTES = {
    "repeats": LUCK_WITHHELD_NOTE,
    "unfinished": "No luck figure for {which}: a run it reads has not finished, so nothing is claimed of it yet.",
    "late": (
        "No luck figure for {which}: it was not named before the campaign's first comparison could be read, so nothing is "
        "claimed of it."
    ),
    "lost": (
        "No luck figure for {which}: the trials that were not graded leave the gap open, so nothing is claimed of it."
    ),
    "disagree": (
        "No luck figure for {which}: the earlier cases and the later ones show different changes, so nothing is claimed of "
        "it."
    ),
    "spent": "No luck figure for {which}: it was read past the last look planned, so nothing is claimed of it.",
    "alone": "No luck figure for {which}: it was read without the campaign's other aspects, so nothing is claimed of it.",
}

#: A forest of likely ranges where some row has none: every case of it moved alike, or it ran under five cases.
NO_RANGE_NOTE = (
    "A mark with no line has no range: its cases all moved alike, were fewer than five, or were tried too unevenly."
)


# --- the gate family's charts (GENERATOR §3, §5.1) ---------------------------------------------------------------

#: A gate matrix's first column's heading, by what its rows are.
GATE_HEADERS: dict[str, str] = {
    "tasks": "Task",
    "readings": "Aspect",
    "floors": "Floor",
    "measures": "Gate",
    "configs": "Gate",
}

#: The pick on a gate matrix's routable row (GENERATOR §3 Routing).
PICK_LABEL = "Cheapest passing"

#: A cross-cutting task's row: its gates hold for every candidate that would take routed traffic (GENERATOR §3).
CROSS_CUTTING_FLAG = "Applies to all traffic"

#: A task row's line: its cases, then its share of traffic where it carries some.
TASK_DETAIL_TEMPLATE = "{cases} cases"
TASK_SHARE_TEMPLATE = "{share} of traffic"

#: A cell where no gate is read in its task: no status to state, only the figures.
NOT_GATED = "Not gated here"

#: A readings cell for an arm the input holds no reading of on that aspect.
NO_READING = "No reading"

#: A floor's status as its pill says it: held is good, unclear borderline, broken a failure.
FLOOR_WORDS: dict[str, str] = {"held": "Held", "unclear": "Unclear", "broken": "Broken"}

#: Why a floor reads as it does: the worst drop its interval allows, against its margin.
FLOOR_REASON_TEMPLATE = "worst drop {drop} against a {margin} margin"

#: A floor that reads another rate than the pass rate (GENERATOR §3: shown apart, never merged with the reading).
FLOOR_READS_TEMPLATE = "reads {rate}"

#: Such a floor beside a reading: the rate it reads, and its status.
FLOOR_ON_TEMPLATE = "Floor on {rate}: {status}"

#: A gate's line as a row's detail says it, by the criterion's direction.
GATE_LINE_WORDS: dict[str, str] = {"higher_is_better": "at least {line}", "lower_is_better": "at most {line}"}

#: Where a gate is read, beyond the whole comparison, as a row's detail adds it.
GATE_PLACE_WORDS: dict[str, str] = {"task": "in every task", "cell": "in every cell", "one_task": "in {task}"}

#: A gate scatter's shaded region: where a point clears both gates.
REGION_LABEL = "Meets both gates"

#: A point's or tile's tooltip line where it clears every gate.
PASSES_EVERY_GATE = "Passes every gate"

#: A scatter's caption where an axis is drawn on a log scale (GENERATOR §5.2).
LOG_AXIS_NOTE = "The {axis} axis is on a log scale: its values span more than ten times."


#: The caption under a dot strip of floors.
FLOOR_STRIP_NOTE = "Each dot is the largest drop its interval allows; a floor holds where the dot stays above its line."

#: A dot's tooltip line where it misses its line.
MISSES_TEMPLATE = "Misses the {line}"

#: The caption under a chart whose horizontal axis is logarithmic: a scatter's x axis, or magnitudes drawn as dots.
LOG_X_NOTE = "The horizontal axis is logarithmic: each step is a multiple."

#: A range bar's tooltip line: its two ends.
RANGE_TEMPLATE = "p50 {p50} · p95 {p95}"

#: A range bar's tooltip line where the input holds only its p95, which is drawn as its end mark alone.
P95_TEMPLATE = "p95 {p95}; no p50 in the evidence"

#: The caption naming the range bars drawn as their p95 alone.
NO_MEDIAN_TEMPLATE = "Drawn at the p95 alone, with no p50 in the evidence: {missing}."

#: A heatmap cell's tooltip line under its place: its value and the cases under it.
CASES_TEMPLATE = "{value} · n = {n}"

#: A heatmap cell's tooltip line where its value is below the floor.
BELOW_TEMPLATE = "Below the {line}"

#: The caption naming which arm a difference heatmap draws less which, and in what unit.
DIFFERENCE_NOTE = "Each cell is {compared} less {base}, {unit}; the small figure is {compared}'s own."

#: What a rate's difference is stated in, in a difference heatmap's caption.
POINTS_WORDS = "in points"

#: What any other difference is stated in, in a difference heatmap's caption.
UNIT_WORDS = "in its own unit"

#: The caption under confusion matrices.
CONFUSION_NOTE = "Rows are the true label and columns the predicted one; each row is shared out to 100%."

#: A plain table chart's column header, by column key.
TABLE_HEADERS = {
    "arm": "Arm",
    "measure": "Measure",
    "value": "Value",
    "change": "Change",
    "luck": LUCK_HEADER,
    "so": SO_HEADER,
    "verdict": "Verdict",
    "figure": "Figure",
    "floor": "Floor",
    "status": "Status",
    "worst_drop": "Largest drop",
    "margin": "Margin",
    "slice": "Slice",
    "trial": "Trial",
    "case": "Case",
    "stratum": "Stratum or task",
    "outcome": "Outcome",
    "reason": "Reason",
    "cell": "Cell",
    "cases": "Cases",
    "axis": "Axis",
    "expected": "True label",
    "predicted": "Predicted label",
    "prefers_control": "Prefers the control",
    "step": "Step along the frontier",
    "per_point": "Price per point",
    "aspect": "Aspect",
    "bar": "Bar",
    "place": "Place",
    "first": "First arm",
    "second": "Second arm",
    "difference": "Difference",
    "interval": "Interval",
    "level": "Level",
    "basis": "Read as",
    "against": "Against",
    "estimate": "Today's figure",
    "line": "Line",
    "distance": "Distance toward passing",
    "settles": "Settles",
    "needed": "Settles it 4 runs in 5",
    "needed_one_sided": "The same, one-sided",
    "setting": "Setting",
    "move": "Move",
    "cost_source": "What spent it",
    "cost": "Cost",
    "gap_share": "Share of the gap",
}

#: What a cost source's row says of its change: how much, then its share of the whole gap where one is stated.
GAP_SHARE_TEMPLATE = "{change}, {share} of the gap"

#: Under a cost split whose paid tools were priced at a rate somebody chose, ``{tools}`` naming them.
SET_RATE_NOTE = "Paid tools ({tools}) are priced at a rate the team set, not at what a provider charged."

#: Under a cost split some of whose calls nobody priced, ``{where}`` naming each arm's source.
UNPRICED_SOURCES_NOTE = "Some calls were not priced, so the cost is at least this much, or not known: {where}."

#: How a step along a price frontier is named: the option it moves from, then the one it moves to.
PRICE_STEP_TEMPLATE = "{first} → {second}"

#: What a chart of price steps says its prices are: a month's at the declared volume, or per 1,000 of what the cost
#: counts, ``{per}`` the phrase (:func:`~threetears.evals.analysis.report.cost_unit.per_count`).
PRICE_STEP_NOTES = {
    True: "Each step's price per point a month at the declared volume: where the best option moves as a point's "
    "price rises.",
    False: "Each step's price per point {per}: where the best option moves as a point's price rises.",
}

#: What a chart or table of price steps says of each step whose gain's interval reaches zero: its price is open above,
#: ``{steps}`` the steps by name (:data:`PRICE_STEP_TEMPLATE`), joined by semicolons.
PRICE_OPEN_NOTE = (
    "No upper bound on {steps}: the gain's interval reaches zero there, so the evidence allows any price per point "
    "above the low end shown."
)

#: An interval column's head in a plain table: the chart's interval level, where it states one (``95% interval``).
INTERVAL_HEADER = "{level} interval"


#: How a target-matrix cell's two levels read together, in a plain table.
CELL_TEMPLATE = "{row} × {column}"

#: How a plain table's rows are ordered, in words.
TABLE_ORDER = "as the chart's query selects them, in the input's order"
