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

__all__ = [
    "APPENDIX_TITLE",
    "BEFORE_RELYING",
    "CAVEAT_LABELS",
    "CAVEATS_TEMPLATE",
    "CAVEAT_REPEATED",
    "CAVEAT_REPEATED_ON",
    "CHECKED_MARK",
    "CLAIM_WORD",
    "COMPARE_CANDIDATE",
    "COMPARE_PLACE",
    "COMPARE_SCORED",
    "CONDITIONS_JOIN",
    "CONDITION_TEMPLATE",
    "CONFIDENCE_SAID",
    "DEGRADED_BLOCK",
    "DEGRADED_TABLE",
    "DEGRADED_PAGE",
    "DIFFERED_ON",
    "DRAFT_OPEN",
    "DRAFT_UNCLEARED",
    "EXPLORE_HEADERS",
    "EXPLORE_TITLE",
    "FINDINGS_TITLE",
    "LATE_NAMED",
    "LATE_ON",
    "LATE_SENTENCE",
    "LEVEL_WORDS",
    "CHECKS_TITLE",
    "METHOD_TITLE",
    "NEXT_TITLE",
    "NOT_READ",
    "NOT_RUN",
    "NO_VERDICT",
    "OMITTED_TITLE",
    "PAGE_WORD",
    "PASS_RATE_NAME",
    "SEVERITY_WORDS",
    "SLOT_TITLES",
    "SMALLER_CAVEATS",
    "SO_HEADER",
    "TANGLED",
    "TANGLED_ALONE",
    "TANGLED_NOWHERE",
    "UNRESOLVED",
]

#: Each page-one entry's title, by its slot word (ANALYST §5's shared vocabulary), where the analyst wrote no lead-in of
#: its own: the title never depends on the story, the campaign or the other entries.
SLOT_TITLES: Final[dict[str, str]] = {
    "recommendation": "Recommendation",
    "what_explains_it": "What explains it",
    "in_its_favour": "In its favour",
    "against_it": "Against it",
    "why_not": "Why not the others",
    "watch": "Watch",
    "next": "Next",
    "the_trade": "The trade",
    "where_it_flips": "Where the answer flips",
    "our_lean": "Our lean",
    "what_settles_it": "What would settle it",
    "what_is_tangled": "What is tangled",
    "known_despite_it": "What we know despite it",
}

#: The pass rate's name on page one, which no input labels: it is what the trials came to, not a measure a host declares.
PASS_RATE_NAME: Final = "pass rate"

#: The comparison table's heads where it compares more than one arm: the column naming each row's arm, and its value.
COMPARE_CANDIDATE: Final = "Candidate"
COMPARE_SCORED: Final = "Its figure"

#: The comparison table's head over its aspects, for a reader who hears the table (the measure's name heads the rows).
COMPARE_PLACE: Final = "Aspect"

#: The head of the comparison table's last column: what the gap comes to.
SO_HEADER: Final = "So"

#: What a comparison cell says for an arm that did not run on the aspect, or ran and holds no figure on the measure.
NOT_RUN: Final = "not run"
NOT_READ: Final = "not read"

#: What the last column says where there is no luck figure to rest a verdict on.
NO_VERDICT: Final = "no verdict"

#: What page one's caveats open on.
BEFORE_RELYING: Final = "Before relying on this"

#: An open caveat's condition, after its sentence.
CONDITION_TEMPLATE: Final = ", which matters if {condition}"

#: What joins the conditions of caveats of one cause that differ.
CONDITIONS_JOIN: Final = ", or if "

#: The fold's summary, over the caveats page one does not say in full: how many, one of them, and where it says none.
SMALLER_CAVEATS: Final[dict[str, str]] = {
    "one": "1 smaller caveat",
    "many": "{count} smaller caveats",
}

#: How sure the call is, by the document's form, in the words of a person who will act on it. ``low`` is said on its own
#: under the headline; the other two are said with the caveats.
CONFIDENCE_SAID: Final[dict[str, str]] = {
    "high": "No caveat is open.",
    "high_if_immaterial": "The answer stands if none of these turns out to matter.",
    "low": "Low confidence: the evidence is thin, whatever the caveats.",
}

#: The sentence of each caveat code assigns, by its kind: the fact alone, with no full stop
#: (:func:`~threetears.evals.analysis.report.call.every_caveat`). ``{name}`` is what the id names, as a reader is
#: shown it (an aspect's or criterion's reader name, a setting in words), never the id. A kind not listed here is
#: labelled by its kind in words.
CAVEAT_LABELS: Final[dict[str, str]] = {
    "aa_check": "The A/A check does not show the test setup level",
    "late": "The {name} was set after the results",
    "judge_uncalibrated": "No person has checked the judge's scoring yet",
    "confound": "{name} also differed between the arms",
    "apparatus": "{name} may have differed between the arms",
    "short_run": "A run fell short of its usable measurements",
    "unsettled": "Left unsettled past its margin on {name}",
    "latency": "Latency is not compared",
    "unreported": "Recorded but not reported: {name}",
    "judge_unstated": "Nothing says which judge scored some of this, or how well it scores",
    "judge_partly_uncalibrated": "No person has checked some of the judges' scoring yet",
    "no_control": "No arm is the control",
    "nothing_declared": "Nothing declares what is good enough",
    "point_estimate": "{name} is cleared on a point estimate",
    "borderline": "{name} is cleared on a borderline reading",
    "best_of_n": "The pick is the best of several candidates",
    "claims_lost": "Some cells lost their {name} claim readings",
    "claims_pending": "Some {name} claim readings are not yet known",
    "claims_unread": "The host's {name} claim reader could not read some cells",
    "claims_silent": "The candidate said nothing on some cells for {name}",
    "claims_web_skipped": "Some {name} claims went unchecked past the web budget",
    "claims_web_unstored": "Some {name} claims had no stored web check to re-grade from",
    "claims_web_lost": "Some {name} web checks failed",
    "claims_web_replayed": "Some {name} web checks read a recording",
    "claims_maps_dropped": "Some {name} cells were stored without their text maps, which did not fit",
}

#: A late criterion's ``{name}`` where its page holds more than one aspect, or another late criterion of its kind:
#: what was set, then the aspect and the measure its id names, by their reader names, so no two lines read alike.
LATE_NAMED: Final[dict[str, str]] = {
    "aspect": "{criterion} on {aspect}",
    "measure": "{criterion} on {measure}",
    "both": "{criterion} on {measure} in {aspect}",
}

#: The criteria set after the results, as one sentence: each named (``the control (character and arrival)``), then the
#: aspects they were set late on where they share them.
LATE_SENTENCE: Final = "{names} were set after the results"
LATE_ON: Final = " on {aspects}"

#: What else differed on some arms only, which is no setting an arm declares; settings that changed together on the same arms, so no difference there belongs to one of them alone; one the report
#: names whose fellows it does not; and one that moved on its own wherever it moved, which tangles with nothing.
DIFFERED_ON: Final = "{name} also differed on {arms}"
TANGLED: Final = "{settings} changed together on {arms}"
TANGLED_ALONE: Final = "{settings} changed along with something else on {arms}"
TANGLED_NOWHERE: Final = "{settings} differed between the arms, and nothing else did"

#: The caveats a claim or a Method item names, by their labels, as the line beside it says them: each distinct label
#: once.
CAVEATS_TEMPLATE = "Caveats: {labels}."

#: A label several of the caveats beside one claim or Method item share (two runs of one arm short of their usable
#: measurements): said once, with how many caveats carry it, as a count in words, and the arms their records name.
CAVEAT_REPEATED_ON = "{label} — {count} of them, on {arms}"

#: The same, where no record among them names an arm.
CAVEAT_REPEATED = "{label} — {count} of them"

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

#: A finished page's line near its top where its editor's review left findings open that block nothing, each listed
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
