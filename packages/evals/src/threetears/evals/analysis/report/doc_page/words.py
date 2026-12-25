"""The words code writes on a report document's page: every line the document has no prose for, one template each.

The analyst writes the page's sentences; code writes its frame: each page-one entry's title by its slot word,
the sentence of each caveat code assigns, page one's comparison and caveat words, the titles of the parts no analyst heads (next steps',
explore's, the appendix's), the explore table's heads, the review findings' severity words, the draft line a page its
editor's review did not clear carries first, and the lines a page read from a stored document adds where part of it no
longer reads. The options table's role words and the Full results tables' words are the shared parts'
(:mod:`~threetears.evals.analysis.report.parts.words`), so the page and the analyst's blocks say them alike.
Held here so a translation replaces them in one place.
"""

from __future__ import annotations

from typing import Final

from threetears.evals.analysis.report.luck_words import UNDECIDED, likely_luck
from threetears.evals.analysis.significance import NOT_TESTED_LABEL

__all__ = [
    "MISSED_UNSHOWN",
    "AGAINST_SAID",
    "ALL_ALIKE",
    "ALL_ALIKE_ON",
    "ALL_PASSED",
    "ANY_COLOUR",
    "APPENDIX_TITLE",
    "BEFORE_RELYING",
    "BEST_OF",
    "CASES_SAID",
    "CAVEATS_TEMPLATE",
    "CAVEAT_LABELS",
    "CHANGE_IF",
    "CHECKED_MARK",
    "CHECKS_TITLE",
    "CLAIM_WORD",
    "CODE_CONDITIONS",
    "COMPARE_CANDIDATE",
    "COMPARE_CHANGE",
    "COMPARE_COSTS",
    "COMPARE_EXTRA",
    "COMPARE_OPTION",
    "COMPARE_PLACE",
    "COMPARE_VALUE",
    "CONDITIONS_JOIN",
    "CONDITION_TEMPLATE",
    "CONFIDENCE_SAID",
    "COST_ACROSS",
    "COST_AGAINST",
    "COST_EACH",
    "COST_GAP",
    "COST_MONTH",
    "COST_MONTHS",
    "COST_MONTH_OF",
    "COST_NO_VOLUME",
    "COST_UNCLEAR",
    "DEGRADED_BLOCK",
    "DEGRADED_PAGE",
    "DEGRADED_TABLE",
    "DIFFERED",
    "DIFFERED_WHY",
    "DO_EITHER",
    "DO_KEEP",
    "DO_NOTHING",
    "DO_PICK",
    "DO_SWITCH",
    "DRAFT_OPEN",
    "DRAFT_UNCLEARED",
    "ENGINE_VERDICTS",
    "EXPLORE_HEADERS",
    "EXPLORE_TITLE",
    "FINDINGS_TITLE",
    "FOR_AND_AGAINST",
    "LATE_CHOICES",
    "LATE_SENTENCE",
    "LEFT_OUT_ON",
    "LEVEL_WORDS",
    "LINE_COLOURS",
    "LUCK_WITHHELD_ON",
    "MANY_ARMS",
    "METHOD_TITLE",
    "NEXT_TITLE",
    "NOTHING_MISSING",
    "NOT_COMPARED",
    "NOT_READ",
    "NOT_READ_ON",
    "NO_RANGE",
    "OBSERVED_NAMES",
    "OMITTED_TITLE",
    "ONE_VERSION",
    "ONLY_ON",
    "OPTIONS_DIFFER",
    "OTHERS_ALIKE",
    "OTHERS_SAID",
    "OVER_COST",
    "OVER_ON",
    "OVER_SHARED",
    "OVER_SHARED_ARM",
    "OWN_FIGURE",
    "PAGE_WORD",
    "PASS_HEAD",
    "PASS_RATE_NAME",
    "RANGE_HEADER",
    "RANGE_LIKELY",
    "RANGE_SAID",
    "RANGE_TITLE",
    "REMARKS_JOIN",
    "REMARK_SAID",
    "RESULTS_MISSING",
    "RESULTS_UNKNOWN",
    "RUNS_ENDED",
    "RUNS_LISTED",
    "RUNS_REMEDY",
    "MONTH_SAID",
    "MONTH_TERM",
    "RUNS_TERM",
    "RUN_ENDED",
    "SCALE_ON",
    "SCALE_SAID",
    "SEVERITY_WORDS",
    "SHORT_RUNS",
    "SLOT_TITLES",
    "SLOT_TITLES_NO_CONTROL",
    "SMALLER_CAVEATS",
    "SMALL_COUNTS",
    "STRIP_TITLES",
    "SURE_ALL",
    "SURE_BOTH",
    "SURE_COST",
    "SURE_FELL",
    "SURE_HEAD",
    "STANDS_ALONE",
    "STANDS_CASES",
    "STANDS_LOOK",
    "STANDS_ON",
    "STANDS_OVER",
    "SURE_LEAD",
    "SURE_LEADS",
    "SURE_LEAD_SHORT",
    "SURE_ON",
    "SURE_ON_MORE",
    "SURE_ON_SHORT",
    "SURE_QUALITY",
    "SURE_SAID",
    "SWITCH_FROM",
    "SWITCH_TO",
    "TABLE_TERM",
    "TANGLED",
    "TANGLED_ALONE",
    "TANGLED_NOWHERE",
    "TESTS_CASES",
    "TESTS_CHECKS",
    "TESTS_SAID",
    "TOO_FEW_ON",
    "TRIED_ONCE",
    "TRIED_TIMES",
    "TRIED_UP_TO",
    "TRIES_SAID",
    "TRIES_UNKNOWN",
    "UNRESOLVED",
]

#: Each page-one entry's title, by its slot word (ANALYST §5's shared vocabulary), where the analyst wrote no lead-in of
#: its own: the title never depends on the story, the campaign or the other entries.
SLOT_TITLES: Final[dict[str, str]] = {
    "recommendation": "What to do",
    "what_explains_it": "What explains it",
    "in_its_favour": "What gets better",
    "against_it": "What gets worse",
    "why_not": "Why not the others",
    "watch": "Watch",
    "next": "Next",
    "the_trade": "The trade",
    "where_it_flips": "What would change this",
    "our_lean": "Our lean",
    "what_settles_it": "What would settle it",
    "what_is_tangled": "What is tangled",
    "known_despite_it": "What we know despite it",
}

#: Over the lines saying what each aspect tests: how many there are, with the cases each ran where every one ran as many,
#: and after a line, how many checks a trial on it has to meet, since a rate over many checks reads lower than one over few.
TESTS_SAID: Final = {"one": "What was tested", "many": "{count} tests"}
TESTS_CASES: Final = {"one": ", on {cases} cases", "many": ", {cases} cases each"}
TESTS_CHECKS: Final = {"one": "{count} check", "many": "{count} checks"}

#: The two entries that say what each side of the call has for it: they head the group, whose heading says what they are
#: read about.
FOR_AND_AGAINST: Final = ("in_its_favour", "against_it")

#: The heading over page one's entries, which says what "better" and "worse" are about: one candidate against the control
#: is what a switch to it would change; several, what leaving the control would; with no control nothing is switched from.
SWITCH_TO: Final = "What switching to {arm} would change"
SWITCH_FROM: Final = "What switching from {control} would change"
OPTIONS_DIFFER: Final = "How the options differ"

#: The same two entries' titles where there is no control: nothing gets better or worse than what is there today.
SLOT_TITLES_NO_CONTROL: Final[dict[str, str]] = {"in_its_favour": "In favour", "against_it": "Against"}

#: The pass rate's name on page one, which no input labels: it is what the trials came to, not a measure a host declares.
PASS_RATE_NAME: Final = "pass rate"

#: The comparison table's head over its candidates' values where it compares more than one: each row names its own.
COMPARE_CANDIDATE: Final = "Candidate"
#: The same where there is no control: the arms are options, none a candidate to take another's place.
COMPARE_OPTION: Final = "Option"

#: The comparison table's head over its aspects, where no line says how many tests there are.
COMPARE_PLACE: Final = "Test"

#: The heads over a compared arm's change and, where each row names its own arm, over its own figure and its extra cost.
#: With no control nothing is switched from, so its change is how it differs.
COMPARE_CHANGE: Final[dict[bool, str]] = {True: "Change if you switch", False: "How it differs"}
COMPARE_VALUE: Final[dict[bool, str]] = {True: "Passes", False: "Reads"}
COMPARE_EXTRA: Final = "Extra"
COMPARE_COSTS: Final = "Costs"

#: What a figure is of its arm, where a phone sets the figure with no column head over it: ``1214 passes 63%``.
OWN_FIGURE: Final[dict[str, str]] = {"passes": "{arm} passes", "spend": "{arm} costs", "other": "{arm}"}

#: Over a block of rows on one aspect, what the arm they are read against came to on each measure, said once.
AGAINST_SAID: Final = "Against {arm}: {values}"

#: A row whose measures are over different cases: which of them is over the shared ones.
OVER_ON: Final = "{measure} {over}"
OVER_COST: Final = "Cost"

#: What a drawn range prints under itself, and why a row draws none.
RANGE_LIKELY: Final = "likely {range}"
RANGE_TITLE: Final = "Change {change}, likely {range}"
NO_RANGE: Final[dict[str, str]] = {
    "repeats": "no range: uneven repeats",
    "unfinished": "no range: a run has not finished",
    "late": "no range: named after the first result",
    "unpaired": "no range: cases not paired",
    "lost": "no range: trials not graded leave it open",
    "disagree": "no range: the cases disagree",
    "spent": "no range: past the last look planned",
    "alone": "no range: read without the campaign's other aspects",
    "few": "no range: under 5 cases",
    "needs": "no range: too few cases",
    "alike": "no range: no case came out differently",
    "unheld": "no range held",
}

#: The table's head over the range or its reason, where a table is laid out in pipes.
RANGE_HEADER: Final = "Likely change"

#: What a comparison cell says for an arm that ran on the aspect and holds no figure on the measure.
NOT_READ: Final = "not read"

#: What the last column says where one side has no figure, so nothing was compared.
NOT_COMPARED: Final = "not compared"

#: What the engine's own test came to, where no luck figure is held: said before its range.
ENGINE_VERDICTS: Final[dict[str, str]] = {
    "improved": "{arm} better",
    "regressed": "{arm} worse",
    "equivalent": "within the margin",
    "not_separated": UNDECIDED,
    "untested": NOT_TESTED_LABEL,
}

#: The rows a long table leaves out, in one line that says what is true of them alone: a row it keeps may read "no clear
#: difference" too. It sends to each one's figure and to how big a difference could still be.
LEFT_OUT_ON: Final = (
    "Left out here: {places}, where luck alone would give each gap at least half the time. The full results give each "
    "figure and how big a difference could still be."
)

#: Over the pass rate's columns: what a pass is, where the campaign's rules say, and what each rate is over: the cases
#: and how often each was tried, never their product, which reads as that many separate cases.
#: A pass an aspect declares the checks of is headed as that, since other checks were graded and count for nothing in it.
PASS_HEAD: Final[dict[str, str]] = {
    "every": "Passed every check",
    "declared": "Passed the checks that count",
    "unstated": "Pass rate",
}
TRIES_SAID: Final = "{head}, {cases} cases tried {tries} each"
TRIES_UNKNOWN: Final = "{head}, of {count} tries each"
#: The same as a line under a table that holds no pass rate.
CASES_SAID: Final = "{cases} cases tried {tries} each."
#: How big a gap the page's own words can miss on this many cases, first under the table, whose head already counts them:
#: ``on`` the tests it is known for where that is not all of them, and ``SIZE_VARIES`` where the tests differ. It names
#: the luck those words are read at, since a launch's estimate of the same run states a figure at another.
MISSED_GAP: Final = (
    "With this many cases, a real gap in pass rate{on} smaller than about {points} points{varies} may not show here as "
    f"likely or clear ({likely_luck()})."
)
#: The same where the campaign is decided on several comparisons, whose words say what is shown among them all.
MISSED_UNSHOWN: Final = "With this many cases, a real gap in pass rate{on} smaller than about {points} points{varies} may not be shown here."
#: The same of the test a margin or a floor is read by, in Method: it asks for more than the page's words do.
STRICT_REACH: Final = (
    "The stricter test, which a margin or a floor is read by, would usually call a gap in pass rate{on} only from about {points} points "
    "up{varies} on this many cases."
)
MISSED_ON: Final = " on {places}"
SIZE_VARIES: Final = " (depending on the test)"
TRIED_ONCE: Final = "once"
TRIED_TIMES: Final = "{count} times"
#: The same where a case or two was tried fewer times.
TRIED_UP_TO: Final = "up to {count} times"

#: Under the table: what its drawn line is, by the colour of the one arm it compares; how far one version run twice read
#: apart; and the aspects a measure was not read on, or luck was withheld on.
RANGE_SAID: Final = "The {colour} line is where the true change likely lies; the upright line is no change."
LINE_COLOURS: Final[dict[str, str]] = {
    "--s1": "blue",
    "--s2": "magenta",
    "--s3": "teal",
    "--s4": "indigo",
    "--s5": "violet",
}
ANY_COLOUR: Final = "coloured"
SCALE_SAID: Final = "{version} run twice differed by {amounts}{on}."
SCALE_ON: Final = " on {measure}"
ONE_VERSION: Final = "One version"
LUCK_WITHHELD_ON: Final[dict[str, str]] = {
    "repeats": "Luck is not measured on {places}: the two ran different numbers of repeats.",
    "unfinished": "Nothing is claimed on {places} yet: a run has not finished.",
    "late": "Nothing is claimed on {places}: it was named after the campaign's first result.",
    "lost": "Nothing is claimed on {places}: the trials that were not graded leave the gap open.",
    "disagree": "Nothing is claimed on {places}: the earlier cases and the later ones show different changes.",
    "spent": "Nothing is claimed on {places}: it was read past the last look planned.",
    "alone": "Nothing is claimed on {places}: it was read without the campaign's other aspects.",
}
NOT_READ_ON: Final = "{measure} was not read on {places}."

#: Under the table of a campaign with no control, where nothing corrects for how many versions a best is picked from.
BEST_OF: Final = "The best of several versions usually looks a little better than it is."

#: Under the table: what the versions it leaves out came to on its first measure, then one of them or a count of them.
OTHERS_SAID: Final = "{measure} of the others against {base}: {others}."
OTHERS_ALIKE: Final = "{arms}, {said}"

#: Under the table: an aspect with too few cases to say anything, with what passed on it where that is one count.
TOO_FEW_ON: Final = "{aspect}: {said}{passed}."
#: Under the table: a measure every version compared read at one end of, on an aspect with too few cases.
ALL_ALIKE_ON: Final = "{measure} on {aspect}"
ALL_ALIKE: Final = " ({value} on each version compared)"
ALL_PASSED: Final = " (every version passed {passed} of {usable})"

#: Under the table: the arm and aspect whose figures leave out the one case the two did not both run.
OVER_SHARED: Final = "On {places} the two are compared over the {cases} both ran."
OVER_SHARED_ARM: Final = "On {places}, {arm} and {base} are compared over the {cases} both ran."

#: What stopped, and what is missing because of it, by its count.
RUN_ENDED: Final = "{count} {on}run {how}"
RUNS_ENDED: Final = "{count} {on}runs {how}"
RESULTS_MISSING: Final[dict[str, str]] = {
    "one": "{missing} result of {planned} is missing",
    "many": "{missing} results of {planned} are missing",
}
RESULTS_UNKNOWN: Final = "how many results are missing is not known"
NOTHING_MISSING: Final = "all {planned} planned results were recorded, so nothing is missing"

#: Method's entry on the same runs: its term, each run by id, and what to do.
RUNS_TERM: Final = "Runs that stopped"

#: Method's entry on every figure a month: what it multiplies, and what it is not.
MONTH_TERM: Final = "Costs a month"
MONTH_SAID: Final = (
    "Each is an estimate: this eval's cost {one} times {volume} {noun} a month, the volume the team gave for all its "
    "traffic together, so it is never added up over the tests. This eval's cost can count calls production does not "
    "make, or leave out some it does."
)

#: What page one's table is read with and had no line for.
TABLE_TERM: Final = "Page one's table"
RUNS_LISTED: Final = "By id: {runs}."
RUNS_REMEDY: Final = (
    "Until every run finishes the pipeline states no verdict: resume them, or leave them out of the campaign."
)

#: What page one's caveats open on.
BEFORE_RELYING: Final = "Before relying on this"

#: An open caveat's condition, after its sentence.
CONDITION_TEMPLATE: Final = ", which matters if {condition}"

#: What joins the conditions of caveats of one cause that differ.
CONDITIONS_JOIN: Final = ", or if "

#: What a stored caveat says in place of a condition, after its sentence, as a sentence of its own.
REMARK_SAID: Final = " {remark}."
REMARKS_JOIN: Final = ". "

#: The fold's summary, over the caveats page one does not say in full: how many, and "more", never "smaller", where one
#: of them could reverse the call.
SMALLER_CAVEATS: Final[dict[bool, dict[str, str]]] = {
    False: {"one": "1 smaller caveat", "many": "{count} smaller caveats"},
    True: {"one": "1 more caveat", "many": "{count} more caveats"},
}

#: The strip under the headline: each part's title. With no control nothing is switched to, and where nothing is
#: recommended either, what to do is what a rerun should settle.
STRIP_TITLES: Final[dict[str, str]] = {
    "do": "What to do",
    "rerun": "What a rerun should settle",
    "sure": "How sure",
    "cost": "What switching costs",
    "cost_choice": "What the choice costs",
    "change": "What would change this",
}

#: What to do, in code's words, where the document writes no recommendation of its own: by what it recommends.
DO_KEEP: Final = "Nothing changes: keep {control}."
DO_SWITCH: Final = "Switch from {control} to {arms}."
DO_EITHER: Final = "Keep {control} or switch to {arms}: the report recommends each."
DO_PICK: Final = "Pick {arms}."
DO_NOTHING: Final = "Nothing changes yet: the report recommends no version."

#: What would change the call, from the condition the document gives its weightiest caveat.
CHANGE_IF: Final = "If {condition}."

#: How sure, counted from the table's bands. A measure's strength, then how its tests fell; "partly shown" where the
#: campaign calls some of them and not the rest.
SURE_COST: Final = "Cost"
SURE_QUALITY: Final = "Quality"
SURE_HEAD: Final[dict[str, str]] = {
    "some": "partly {clear}",
    "shown": "partly shown",
    "within": "within the margin",
    "open": UNDECIDED,
    "few": "too few cases to tell",
    "none": "no luck figure",
}
SURE_ALL: Final = "in all {count} tests"
SURE_BOTH: Final = "in both tests"
SURE_ON: Final = "on {count} of {tests} tests"
SURE_ON_SHORT: Final = "on {count} of {tests}"
SURE_ON_MORE: Final = "on {count}"
#: How a test fell that no band speaks for.
SURE_FELL: Final[dict[str, str]] = {
    "within": "within the margin",
    "few": "too few cases to tell",
    "none": "no luck figure",
}
#: How sure a measure the campaign is not decided on is: its luck as a number, and no word for it.
SURE_LEAD: Final = "**{name}:** luck alone would do this {luck} of the time, a lead."
SURE_LEAD_SHORT: Final = "**{name}** a lead (luck {luck})"
#: What the call stands on: the surest figure it turns on, among how many comparisons, over how many cases, and which read
#: this is where no number of them was planned.
STANDS_ON: Final = "{test}: luck alone would do this {luck}{over}."
STANDS_ALONE: Final = "Luck alone would do this {luck}{over}."
STANDS_OVER: Final = ", over {count} comparisons"
STANDS_CASES: Final = "{cases} cases, each run {tries}."
STANDS_LOOK: Final = "This is read {count}, and no number of reads was planned."
#: With no control: page one's one statement of what that leaves open, so no verdict in the table hedges for it.
SURE_LEADS: Final = "No version was named the control before the run, so a rerun has to confirm any difference."

#: What switching costs: the gap over the tests, a range and never a sum, per what the table's cost is per; then a month
#: of it, where a volume is set, saying what it multiplies.
COST_GAP: Final[dict[str, str]] = {
    "more": "{amount} more",
    "less": "{amount} less",
    "mixed": "{low} less to {high} more",
    "none": "Nothing more",
}
COST_AGAINST: Final = " than {arm}"
#: The same under several arms' lines, which share it.
COST_EACH: Final = "each against {arm},"
COST_ACROSS: Final = ", depending on the test"
#: Which tests a saving or an extra cost is not shown on, beside it: the one a campaign has, the one or two by name, how
#: many of several, or every one.
COST_UNCLEAR: Final[dict[str, str]] = {
    "one": " (not clear)",
    "named": " (not clear on {places})",
    "some": " (not clear on {count} of {tests} tests)",
    "all": " (not clear on any test)",
}
COST_ABOUT: Final = "about {gap}"
COST_MONTH: Final = "{gap} a month: this eval's cost {one} times the team's estimate of {volume} {noun} a month."
#: The same where several arms are compared: each arm's on its own line, then what every one multiplies.
COST_MONTH_OF: Final = ", or {gap} a month"
COST_MONTHS: Final = "A month is this eval's cost {one} times the team's estimate of {volume} {noun} a month."
COST_NO_VOLUME: Final = "Per month: not known, no {one} volume is set."

#: How sure the call is, by its form, where no luck figure in the table says how sure each gap is.
SURE_SAID: Final[dict[str, str]] = {
    "high": "High, with no caveat open.",
    "high_if_immaterial": "High, unless a caveat turns out to matter.",
    "low": "Low confidence: the evidence is thin.",
}

#: How sure the call is, by the document's form, in the words of a person who will act on it. ``low`` is said on its own
#: under the headline; the other two are said with the caveats.
CONFIDENCE_SAID: Final[dict[str, str]] = {
    "high": "No caveat is open.",
    "high_if_immaterial": "The answer stands if none of these turns out to matter.",
    "low": "Low confidence: the evidence is thin.",
}

#: The sentence of each caveat code assigns, by its kind: the fact alone, with no full stop
#: (:func:`~threetears.evals.analysis.report.call.every_caveat`). ``{name}`` is what the id names, as a reader is
#: shown it (an aspect's or criterion's reader name, a setting in words), never the id; ``{arms}`` the arms it is about,
#: and ``{s}`` their verb's ending. A kind not listed here is labelled by its kind in words.
CAVEAT_LABELS: Final[dict[str, str]] = {
    "aa_check": "One version run twice did not come out even",
    "judge_uncalibrated": "We have no record of a person checking the judge's scoring",
    "confound": "{name} also differed between the arms",
    "apparatus": "{name} may have differed between the arms",
    "short_run": "a run{arms} lost part of its measurements",
    "unsettled": "On {name}, a loss bigger than the declared margin is not ruled out",
    "latency": "Latency is not compared",
    "unreported": "Recorded but not reported: {name}",
    "judge_unstated": "Nothing says which judge scored some of these figures",
    "judge_partly_uncalibrated": "We have no record of a person checking some of the judges' scoring",
    "no_control": "No arm is the control",
    "nothing_declared": "Nothing declares what is good enough",
    "pass_check_unread": "On {name}, a check a pass is made of was read less often for {arms}",
    "point_estimate": "{arms} clear{s} the line for “{name}”, but nothing measured how firmly",
    "borderline": "{arms} clear{s} the line for “{name}” by less than this run can measure",
    "best_of_n": "The pick is the best of several candidates",
    "claims_lost": "Some cells lost their {name} claim readings",
    "claims_pending": "Some {name} claim readings are not yet known",
    "claims_unread": "The host's {name} claim reader could not read some cells",
    "claims_silent": "The candidate said nothing on some cells for {name}",
    "claims_unchecked": "Nothing checked whether some {name} claims are true",
    "claims_dropped": "Some {name} claims were dropped before they were checked",
    "claims_web_skipped": "Some {name} claims went unchecked",
    "claims_web_unstored": "Some {name} claims had no stored web check to re-grade from",
    "claims_web_lost": "Some {name} web checks failed",
    "claims_web_replayed": "Some {name} web checks read a recording",
    "claims_maps_dropped": "Some {name} cells were stored without their text maps, which did not fit",
}

#: What the engine saw differ while the arms ran, which no declared setting names, as a reader would say it: by its
#: confound's dimension.
OBSERVED_NAMES: Final[dict[str, str]] = {
    "observed:reasoning_ratio": "the share of output spent reasoning",
    "served_model:candidate": "the model that answered",
}

#: Why something else that differed matters, after its sentence, where the document says when it does.
DIFFERED_WHY: Final = ", so part of any difference may come from that"

#: Several runs that fell short, as one sentence.
SHORT_RUNS: Final = "{count} runs{arms} lost part of their measurements"

#: The choices made after the results were in, as one sentence: how many, then each in plain words with the aspects it was
#: late on (``what to compare against (billing, refunds)``).
LATE_SENTENCE: Final[dict[str, str]] = {
    "one": "one choice was made after the results were in: {choices}",
    "many": "{count} choices were made after the results were in: {choices}",
}

#: What each criterion a campaign declares decides, as a reader would say it: what was chosen late, never the engine's
#: word for it. A kind not listed here reads as its own words.
LATE_CHOICES: Final[dict[str, str]] = {
    "aspect": "which aspects to test",
    "control": "what to compare against",
    "primary_reading": "what counts as winning",
    "pass_rule": "what counts as a pass",
    "margin": "how much worse is still acceptable",
    "floor": "how low a result may go",
    "bar": "the level to reach",
    "gate": "the line an option must pass",
    "guardrail": "what must not get worse",
}

#: The arms a line is about, where naming each would be a list no reader finishes.
MANY_ARMS: Final = "{count} options"

#: A small count as a sentence says it.
SMALL_COUNTS: Final[dict[int, str]] = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}

#: When each caveat code assigns matters, where the document lands it on a claim and gives no condition: the clause that
#: finishes :data:`CONDITION_TEMPLATE`.
CODE_CONDITIONS: Final[dict[str, str]] = {
    "judge_uncalibrated": "the judge favours one arm",
    "judge_unstated": "the judge favours one arm",
    "judge_partly_uncalibrated": "the judge favours one arm",
    "confound": "that made the difference, not the change being tested",
    "apparatus": "that made the difference, not the change being tested",
    "short_run": "the trials it lost would have gone another way",
    "unsettled": "the true change is past the margin",
    "no_control": "one arm is said to beat another",
    "nothing_declared": "there is a line none of these results was held to",
    "pass_check_unread": "the trials left out for it would have come out unlike those counted",
    "point_estimate": "the true figure is on the other side of the line",
    "borderline": "the true figure is on the other side of the line",
    "best_of_n": "the pick leads by little",
}

#: What else differed on some arms only, which is no setting an arm declares; settings that changed together on the same arms, so no difference there belongs to one of them alone; one the report
#: names whose fellows it does not; and one that moved on its own wherever it moved, which tangles with nothing.
DIFFERED: Final = "{settings} also differed"
TANGLED: Final = "{settings} changed together"
TANGLED_ALONE: Final = "{settings} changed along with something else"

#: The caveats that are all about arms the comparison leaves out, under those arms' name.
ONLY_ON: Final = "{arms} only: {facts}"
TANGLED_NOWHERE: Final = "{settings} differed between the arms, and nothing else did"

#: The caveats a claim or a Method item names, by their labels, as the line beside it says them: each distinct label
#: once.
CAVEATS_TEMPLATE = "Caveats: {labels}."

#: How a checked caveat's line is marked in Markdown and the page text: code's, not a caveat left open.
CHECKED_MARK = "(checked)"

#: What a figure key that no longer resolves prints, on a page read from a stored document.
UNRESOLVED = "—"

#: The one note a page read from a stored document carries where some of it no longer reads on its snapshot.
DEGRADED_PAGE = (
    "Part of this report no longer reads on its campaign's data as this version reads it: a figure that no longer "
    "resolves prints as —, and a block that no longer draws prints as its values or its caption alone. Regenerate the "
    "report to redraw it."
)

#: Under a block that no longer draws as its kind but whose values still do: they print as a table.
DEGRADED_TABLE = "This block no longer draws as it was written; its values are shown as a table."

#: Under a block that no longer draws at all: its caption stands alone.
DEGRADED_BLOCK = "This block no longer draws on this campaign's data; only its caption is shown."

#: The explore part's heading.
EXPLORE_TITLE = "What you could change"

#: The explore table's column heads.
EXPLORE_HEADERS: Final[dict[str, str]] = {
    "control": "What you could change",
    "binds": "What it decides",
    "outcome": "What happens as it moves",
}

#: The next steps' heading.
NEXT_TITLE = "Next steps"

#: The appendix's divider: what follows it is the record, not the story.
APPENDIX_TITLE = "Full results"

#: The heading of the record code lays out after the document where every trial's record is asked for (the campaign's
#: folds, as the code-only page draws them): code's, never the analyst's.
EVIDENCE_TITLE = "Evidence record"

#: The omitted list's heading (``report-doc/1``: ``omitted[]``).
OMITTED_TITLE = "Left out, and why"

#: Method's heading in the appendix, apart from what was left out.
METHOD_TITLE = "Method"

#: The heading of the appendix's list defining each goal check's name by its expression: the one place a report
#: document's page prints a check's expression beside the name its tables use.
CHECKS_TITLE = "Checks"

#: A draft's line, first on its page under the masthead: its editor's review left findings open, each listed under
#: :data:`FINDINGS_TITLE`. ``{count}`` is how many, with its noun (``1 finding``, ``6 findings``).
DRAFT_OPEN = "Draft: its editor's review left {count} open."

#: A draft's line where its editor's review failed on its scores alone and left no finding to list.
DRAFT_UNCLEARED = "Draft: its editor's review did not pass it."

#: A finished page's line, last on page one, where its editor's review left findings open that block nothing, each listed
#: under :data:`FINDINGS_TITLE`, last in the appendix. ``{count}`` is how many, with its noun (``1 review finding``).
FINDINGS_OPEN = "{count} open, listed at the end."

#: The heading of the editor's findings left unresolved, in Method.
FINDINGS_TITLE = "Review findings left open"

#: Each finding's severity, as Method prints it.
SEVERITY_WORDS: Final[dict[str, str]] = {"must_fix": "Must fix", "should_fix": "Should fix"}

#: How a finding names the claim it is about (by its place on the page), or the page as a whole.
CLAIM_WORD = "Claim {place}"
PAGE_WORD = "The page"

#: How the page text states a block's interval level, unit, axis and reference line, where it has each.
LEVEL_WORDS: Final[dict[str, str]] = {
    "level": "level {value}",
    "unit": "unit {value}",
    "domain": "axis {value}",
    "reference": "reference line: {value}",
}
