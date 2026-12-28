"""What a page says of how it came to be: the question, quoted whole as the campaign asks it; one caveat line for each
disclosure that holds across the report; and where each is stated as data, once.

A report-wide disclosure is said once, at the level it holds on: one line on the first screen, worded as what it
means for the readings, and its detail in one place. On a campaign's page the detail is a row of Design &
provenance, and no aspect's fold repeats it; on an aspect's own page it is the aspect's methods. It is never recited
per aspect or per finding, and it never lowers a reading or a recommendation: a criterion set after its readings
were visible is disclosed, never a demotion, since its readings read as any others. When the runs ran is never said.
These disclosures are report-wide:

- **criteria set late**: a criterion (an aspect, the control, a margin, a bar, a guardrail's margin or a floor) set
  after the readings it judges were visible, or whose time is not recorded;
- **results with no ordered time**, of which whether a criterion came after them is not known;
- **latency read under concurrency**, which every comparison leaves out;
- **request settings not confirmed**, for the judge or the simulated user;
- **a judge not yet calibrated** against people's labels, whose scores are then directional
  (``AnalysisContextBundle.judge_evidence_tiers``): a state with its next step, never a failure; and a claims judge
  whose verdicts no person has checked, whose claim readings are then directional (each claim reading's arms'
  ``evidence_tier``);
- **a declared pass not read alike on every arm**: a check it is made of was read on a smaller share of one arm's
  trials than of another's.

Each of these has its line on the first screen (:func:`caveat_blocks`) and its detail one step down
(:func:`provenance_blocks`, :func:`aspect_provenance_blocks`, :func:`setup_disclosure`, :func:`calibration_blocks`).
One more has its detail only: **cost as routed**, that every cost figure is what the runs' provider
routing charged, not the model's alone, is one row of Design & provenance on a campaign's page and one methods line
on an aspect's, never a first-screen line (owner reading, 2026-11-06: to a business reader the cost is what it costs).
What an aspect's fold on a campaign's page leaves out because the campaign states it (:func:`for_the_campaign`) is
found by the marks those carry, never by their words.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Final, Literal

from threetears.evals.analysis.arms import arm_names, short_digest
from threetears.evals.analysis.contention import reader_latency_sentence
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, CriterionKind, LateCriterion
from threetears.evals.analysis.bundle.trials import arms_short_of_a_check
from threetears.evals.analysis.report.campaign.aa_words import (
    aa_checks_of,
    aa_opens,
    aa_replayed,
    aa_sentences,
    aa_separated,
)
from threetears.evals.analysis.report.campaign.common import named_arms
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.report.aspect.contrasts import RANGE_LEVEL_ANCHOR
from threetears.evals.analysis.report.campaign.warnings import listed, where
from threetears.evals.analysis.floors import floor_statement
from threetears.evals.analysis.promise import is_whole_campaign, promise
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.comparison_luck import decided_family
from threetears.evals.analysis.report.keys.luck import ChangeLuck, comparison_change, luck_explained
from threetears.evals.analysis.report.luck_words import says_luck, shown_means
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.report.model import (
    DisclosureBlock,
    DisclosureSource,
    Report,
    ReportBlock,
    ReportSection,
    TableBlock,
    TableCell,
    TableColumn,
)
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.style import judged_name
from threetears.evals.analysis.style import ArmName
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.analysis.style import measure_name_of

__all__ = [
    "aspect_provenance_blocks",
    "calibration_blocks",
    "caveat_blocks",
    "calibration_sentences",
    "for_the_campaign",
    "provenance_blocks",
    "question_blocks",
    "setup_disclosure",
    "timing_caveats",
]

#: The line in the question's place where a campaign that compares arms asks none: what the page is, said once, so
#: no reading under it says it again. The glossary's ``exploratory`` says what then decides it.
_EXPLORATORY = "Exploratory comparison."

#: A report-wide disclosure's kind, each with a line on the first screen.
_Kind = Literal["late", "untimed", "latency", "settings", "judge", "aa", "pass"]

#: The id each report-wide caveat line carries, by its kind: the mark a fold leaves it out by.
_CAVEAT_ANCHORS: dict[_Kind, str] = {
    "late": "caveat-late",
    "untimed": "caveat-untimed",
    "latency": "caveat-latency",
    "settings": "caveat-settings",
    "judge": "caveat-judge",
    "aa": "caveat-aa",
    "pass": "caveat-pass",
}

#: What each report-wide caveat line speaks for, by its kind. A judge's is said as how its scores were measured;
#: ``calibration`` is its detail's, the state with its next step.
_CAVEAT_SOURCES: dict[_Kind, DisclosureSource] = {
    "late": "timing",
    "untimed": "timing",
    "latency": "measurement",
    "settings": "measurement",
    "judge": "measurement",
    "aa": "apparatus",
    "pass": "measurement",
}

#: A disclosure whose detail is stated in full one step down: on an aspect's own page in its methods (the judge's in
#: what was not tested), on a campaign's page as a row of Design & provenance.
_SetupKind = Literal["latency", "settings", "judge", "judge_checked", "cost", "aa"]

#: The id an aspect's own line stating a disclosure in full carries, by its kind.
_SETUP_ANCHORS: dict[_SetupKind, str] = {
    "latency": "setup-latency",
    "settings": "setup-settings",
    "judge": "setup-judge",
    "judge_checked": "setup-judge-checked",
    "cost": "setup-cost",
    "aa": "setup-aa",
}

#: What an aspect's own methods line stating a disclosure in full speaks for, by its kind.
_SETUP_SOURCES: dict[Literal["latency", "settings", "cost", "aa"], DisclosureSource] = {
    "latency": "measurement",
    "settings": "measurement",
    "cost": "cost",
    "aa": "apparatus",
}

#: Each disclosure's name in the Design & provenance table, in the order its rows are laid out.
_SETUP_NAMES: tuple[tuple[_SetupKind, str], ...] = (
    ("latency", "latency read under concurrency"),
    ("settings", "request settings not confirmed"),
    ("judge", "judge scores directional"),
    ("judge_checked", "judge checked against people"),
    ("cost", "cost as routed"),
    ("aa", "A/A check"),
)

#: The tables stating the report-wide disclosures' detail, on a campaign's page and an aspect's own.
_PROVENANCE_TABLES = frozenset({"criteria_set", "test_setup"})


#: The mark of the line that explains luck, which a campaign's page or the written report it sits in says once.
LUCK_ANCHOR = "how-to-read-luck"
#: The mark of the line under it, on what "shown" promises.
_SHOWN_ANCHOR = "what-shown-means"


def luck_blocks(
    bundles: Sequence[AnalysisContextBundle],
    *,
    names: AspectNames,
    section: Literal["header", "answer"],
    pairs: Mapping[str, Sequence[ChangeLuck]] | None = None,
    rowed: bool = True,
    led: str = "",
    whole: bool = True,
    in_parts: Collection[str] = (),
) -> list[ReportBlock]:
    """The line that explains the luck figure and its bands, near the top of the page, then what "shown" promises where a
    campaign is decided on what it lays out. It stands wherever a comparison that is judged holds a figure, in a row of the
    page's own table or not (a quick comparison whose graders all give numbers has no such row), and wherever the page's first
    line speaks of luck (:func:`~threetears.evals.analysis.report.luck_words.says_luck`), over a lead too. Nothing where the
    page prints none: no comparison there holds one (one under the case floor states no change), only leads do and no row or
    first line gives theirs, or an arm is read in parts (one per answering model), which only a fold lays out.

    :param bundles: The evidence the page reads.
    :param names: What the page calls each aspect.
    :param section: Where the page's lead is, which the lines follow.
    :param pairs: The luck of each pair of versions compared, by aspect, where the campaign names no control
        (:func:`~threetears.evals.analysis.report.campaign.scorecard.pair_lucks`).
    :param rowed: Whether a row of the page's own table prints a figure, a lead's among them.
    :param led: The page's first line, as printed.
    :param whole: Whether ``bundles`` are every aspect of the campaign, as its own page's are. An aspect's own page holds one,
        and says how often the campaign would call anything only where no other aspect could change it
        (:func:`~threetears.evals.analysis.promise.is_whole_campaign`).
    :param in_parts: The aspects where an arm is read in parts (``CampaignReadings.answer_splits``), whose other arms have
        their figures in the page's table.
    :return: The lines, or nothing.
    """
    on = {
        bundle.aspect: [
            change
            for family in bundle.multiple_comparisons.stated_families()
            for comparison in family.comparisons
            if PageForms.small_n(comparison) is None and (change := comparison_change(bundle, comparison)) is not None
        ]
        for bundle in bundles
    }
    paired = bool(pairs) and not any(on.values())
    if paired:
        on = {aspect: list(changes) for aspect, changes in (pairs or {}).items()}
    held = [change for changes in on.values() for change in changes]
    judged = any(
        not change.lead and not change.silent
        for bundle in bundles
        if bundle.aspect not in in_parts
        # An aspect no pair of which is judged has none.
        for change in on.get(bundle.aspect, ())
    )
    if not held or not (rowed or paired or judged or says_luck(led)):
        return []
    over = next((change.over for change in held if change.over is not None), None)
    decided = [family for bundle in bundles if (family := decided_family(bundle)) is not None]
    said = luck_explained(
        {names(aspect): changes for aspect, changes in on.items()},
        rereads=_read_again(bundles) if paired else any(family.look_alpha is not None for family in decided),
    )
    means = _shown_said(bundles, pairs=paired, whole=whole) if over is not None else ""
    return [
        DisclosureBlock(section=section, source="comparisons", text=said, anchor=LUCK_ANCHOR),
        *([DisclosureBlock(section=section, source="comparisons", text=means, anchor=_SHOWN_ANCHOR)] if means else []),
    ]


def _read_again(bundles: Sequence[AnalysisContextBundle]) -> bool:
    """Whether a campaign may be read more than once, so that a read spends only a part of its 1 in 20."""
    looks = [one.reading_scope.looks for one in bundles]
    return any(one is None or read_share(one.planned, one.taken) < 1 for one in looks)


def _shown_said(bundles: Sequence[AnalysisContextBundle], *, pairs: bool, whole: bool) -> str:
    """What "shown" promises over a campaign's aspects (:func:`~threetears.evals.analysis.report.luck_words.shown_means`);
    empty where an aspect does not count its cases. Without the campaign's other aspects a rate is left out, though why there
    is none to give is said whichever aspect it is of."""
    cases = [
        board.depth.cases
        for bundle in bundles
        for board in bundle.scoreboard
        if board.depth is not None and board.depth.cases
    ]
    if not cases:
        return ""
    promised = promise(bundles, pairs=pairs)
    rate = whole or promised.at_most is None or all(map(is_whole_campaign, bundles))
    return shown_means(promised.at_most, fewest=min(cases), unknown=promised.unknown, apart=promised.apart, rate=rate)


def question_blocks(campaign: EvalCampaign, *, compares: bool) -> list[ReportBlock]:
    """The campaign's question, quoted whole on one line, the first under the title; where it asks none and the page
    compares arms, what the page is (``Exploratory comparison.``), once, its word linked to the glossary; where it
    asks none of one arm measured, nothing: the lead says what the page is, the arm's figure and its count.

    :param campaign: The campaign.
    :param compares: Whether the page compares arms (a change or a choice), not one arm measured.
    :return: The question's line, the line saying the page is exploratory, or nothing.
    """
    if not campaign.question.strip():
        if not compares:
            return []
        return [DisclosureBlock(section="answer", source="comparisons", text=_EXPLORATORY, term="exploratory")]
    return [DisclosureBlock(section="answer", source="basis", text=f'"{" ".join(campaign.question.split())}"')]


def _lines(bundles: Sequence[AnalysisContextBundle], names: AspectNames | None = None) -> list[tuple[_Kind, str]]:
    """Each report-wide disclosure that holds, with its one line: the one construction every surface says it by, each
    aspect by what ``names`` calls it (else by :func:`aspect_name`)."""
    total = len(bundles)
    named = names if names is not None else AspectNames.of(bundles)
    lines: list[tuple[_Kind, str]] = []
    if late := [bundle for bundle in bundles if bundle.reading_scope.late_criteria]:
        lines.append(("late", _late_line(late, [named(bundle.aspect) for bundle in late], total)))
    if untimed := [bundle for bundle in bundles if bundle.reading_scope.untimed_results]:
        count = sum(bundle.reading_scope.untimed_results for bundle in untimed)
        on = where([named(bundle.aspect) for bundle in untimed], total)
        lines.append(("untimed", _UNTIMED_LINE["one" if count == 1 else "other"].format(count=count, where=on)))
    if contended := [named(bundle.aspect) for bundle in bundles if bundle.latency_contended]:
        lines.append(("latency", _LATENCY_LINE.format(where=where(contended, total))))
    if unconfirmed := [named(bundle.aspect) for bundle in bundles if bundle.request_settings_disclosure]:
        lines.append(("settings", _SETTINGS_LINE.format(where=where(unconfirmed, total))))
    if directional := [named(bundle.aspect) for bundle in bundles if _directional_sentences(bundle)]:
        lines.append(("judge", _JUDGE_LINE.format(where=where(directional, total))))
    if opened := [bundle for bundle in bundles if aa_opens(bundle)]:
        lines.append(("aa", _aa_line(opened, [named(bundle.aspect) for bundle in opened], total)))
    short = [
        named(bundle.aspect)
        for bundle in bundles
        if arms_short_of_a_check({board.variant_key: board for board in bundle.scoreboard})
    ]
    if short:
        lines.append(("pass", _PASS_LINE.format(where=where(short, total))))
    return lines


def _late_line(late: Sequence[AnalysisContextBundle], names: Sequence[str], total: int) -> str:
    """The first screen's one line on the criteria set after the results, naming what was: an aspect as what was chosen, by
    its name, with its own criteria beside it, and with no aspect among them each criterion by the aspects it is on."""
    criteria = [criterion for bundle in late for criterion in bundle.reading_scope.late_criteria]
    held = {criterion.criterion for criterion in criteria}
    # In the order a design declares them: the aspect, the control, the margin, then its bars, guardrails, floors.
    kinds = [kind for kind in _LATE_NOUNS if kind in held]
    nouns = [_LATE_NOUNS[kind] for kind in kinds]
    unrecorded = any(criterion.set_at is None for criterion in criteria)
    # Past three kinds the line says criteria, and the table one step down names each. So it does where some of the aspects
    # were themselves chosen late and others hold another criterion that was: no one sentence is true of both.
    chosen_late = [any(one.criterion == "aspect" for one in bundle.reading_scope.late_criteria) for bundle in late]
    named = len(kinds) <= 3 and (all(chosen_late) or not any(chosen_late))
    if named and any(chosen_late):
        some = 1 < len(names) < total
        whose = "their" if some else "its"
        which = f"The aspect {names[0]}" if len(names) == 1 else where(names, total) if some else "Each aspect"
        what = listed([which, *(f"{whose} {noun}" for noun in nouns[1:])])
        return _LATE_ASPECT_LINE[unrecorded]["other" if some or len(kinds) > 1 else "one"].format(
            what=what, whose=whose
        )
    several = len(kinds) > 1 or any(
        sum(criterion.criterion == kinds[0] for criterion in bundle.reading_scope.late_criteria) > 1 for bundle in late
    )
    what = f"The {listed(nouns)}" if named else "Criteria"
    return _LATE_LINE[unrecorded]["other" if several else "one"].format(what=what, where=where(names, total))


def _aa_line(opened: Sequence[AnalysisContextBundle], names: Sequence[str], total: int) -> str:
    """The first screen's one line on the A/A checks that did not show the setup level: the aspects where one separated
    (the setup alone moves a reading there), then those where none could be made because both set-ups replayed a
    recording, then those where one came out undecided or does not speak for every arm."""
    separated: list[str] = []
    replayed: list[str] = []
    rest: list[str] = []
    for bundle, name in zip(opened, names, strict=True):
        short = [check for check in aa_checks_of(bundle) if check.result != "met"]
        if any(aa_separated(check) for check in short):
            separated.append(name)
        elif all(aa_replayed(check) for check in short):
            replayed.append(name)
        else:
            rest.append(name)
    said = []
    if separated:
        said.append(
            f"The A/A check separated on {where(separated, total)}: an arm set up twice read differently from itself, "
            "so the test setup alone moves those readings."
        )
    if rest:
        said.append(f"The A/A check does not show the test setup level for every arm on {where(rest, total)}.")
    if replayed:
        said.append(f"The A/A check could not be made on {where(replayed, total)}: both set-ups replayed a recording.")
    return " ".join(said)


#: What a late criterion of each kind is called where the late line names what was set late.
_LATE_NOUNS: dict[CriterionKind, str] = {
    "aspect": "aspect",
    "control": "control",
    "margin": "margin",
    "bar": "bar",
    "primary_reading": "primary reading",
    "pass_rule": "rule for what counts as a pass",
    "guardrail": "guardrail margin",
    "floor": "floor",
}

#: The line for criteria set after their readings were visible, naming what was set, by whether any has no recorded
#: time and by count. It leads the report-wide caveats, the one set apart as a flag
#: (:data:`~threetears.evals.analysis.report.blocks.FLAGGED_CAVEATS`).
_LATE_LINE = {
    False: {
        "one": "{what} on {where} was set after the results there existed, so it was not fixed in advance.",
        "other": "{what} on {where} were set after the results there existed, so they were not fixed in advance.",
    },
    True: {
        "one": "{what} on {where} was set after its results existed or has no recorded time, so it is not shown "
        "fixed in advance.",
        "other": "{what} on {where} were set after its results existed or have no recorded time, so they are not "
        "shown fixed in advance.",
    },
}
#: The same line where an aspect is among them. What is recorded of an aspect is when it was put to the campaign's question,
#: so it is said to be chosen, never set on itself.
_LATE_ASPECT_LINE = {
    False: {
        "one": "{what} was chosen after {whose} results existed, so it was not fixed in advance.",
        "other": "{what} were chosen after {whose} results existed, so they were not fixed in advance.",
    },
    True: {
        "one": "{what} was chosen after {whose} results existed or has no recorded time, so it is not shown fixed in "
        "advance.",
        "other": "{what} were chosen after {whose} results existed or have no recorded time, so they are not shown "
        "fixed in advance.",
    },
}
#: The line for results with no time that can be ordered, by count form.
_UNTIMED_LINE = {
    "one": "{count} result on {where} carries no time that can be ordered, so whether a criterion was set after it "
    "was visible is not known.",
    "other": "{count} results on {where} carry no time that can be ordered, so whether a criterion was set after "
    "they were visible is not known.",
}

#: The line for latency read under concurrency, which every comparison leaves out, whatever share of it that is.
_LATENCY_LINE = (
    "Latency read while other runs executed beside it is left out of every comparison on {where}; launching with "
    "`measure_latency=True` reads it clean."
)

#: The line for request settings a judge's or a simulated user's client did not confirm as sent.
_SETTINGS_LINE = (
    "Request settings on {where} were not confirmed as sent, so the judge or the simulated user there may have run on "
    "other settings than asked."
)


#: The line for a judge not yet calibrated against people's labels: what that makes its scores, and what changes it.
#: Its detail, which judge and how many outputs to rate, is one step down (:func:`calibration_blocks`).
_JUDGE_LINE = "Judged scores on {where} are directional until people's labels calibrate the judge."


#: The line for a declared pass an arm was not read on in full: which check and which arm, the aspect's pass rule says.
_PASS_LINE = (
    "The pass rates on {where} leave out different shares of trials: a check a pass is made of was read less often on "
    "some arm, and a trial missing it has no pass or fail."
)


def timing_caveats(bundles: Sequence[AnalysisContextBundle], names: AspectNames | None = None) -> list[str]:
    """The report's caveat lines on when its criteria were set, as its first screen says them: one if any criterion
    was set after the readings it judges were visible or has no recorded time, one if any result carries no time that
    can be ordered. An analysis's listing line says these after its warnings.

    :param bundles: Each aspect's evidence, in the campaign's order; one for an aspect's own page.
    :param names: What the page calls each aspect; None names each by :func:`aspect_name`.
    :return: The lines; none where every criterion came before its readings and every result is timed.
    """
    return [line for kind, line in _lines(bundles, names) if kind in ("late", "untimed")]


def caveat_blocks(
    bundles: Sequence[AnalysisContextBundle], *, section: ReportSection, names: AspectNames | None = None
) -> list[ReportBlock]:
    """A page's first-screen caveat lines, after what warns: when its criteria were set, results with no ordered time,
    latency read under concurrency, request settings not confirmed, a judge not yet calibrated, each once for the
    whole page, naming where it holds; each carries the id its kind marks it by.

    :param bundles: Each aspect's evidence, in the campaign's order; one for an aspect's own page.
    :param section: The first-screen section they sit in: ``warnings`` on a campaign's page, ``header`` on an
        aspect's.
    :param names: What the page calls each aspect; None names each by :func:`aspect_name`.
    :return: The lines; none where nothing holds.
    """
    return [
        DisclosureBlock(
            section=section,
            source=_CAVEAT_SOURCES[kind],
            text=line,
            anchor=_CAVEAT_ANCHORS[kind],
            # The judged scale is one click from the first screen: the judge's line links its glossary entry.
            term="judged score" if kind == "judge" else None,
        )
        for kind, line in _lines(bundles, names)
    ]


#: The detail on a page that prints any cost figure: what an eval spent depends on which providers served its calls,
#: which can differ by several times for one model, while its quality does not (owner, 2026-10-25). It is said one step
#: down, never on the first screen (owner reading, 2026-11-06).
COST_ROUTING_CAVEAT = (
    "Each cost figure reflects the provider routing of the runs it was measured on, not the model alone."
)


def priced_aspects(bundles: Sequence[AnalysisContextBundle]) -> list[str]:
    """The aspects on which any arm carries a cost, by label, in the campaign's order: where the page prints a cost
    figure and the writer's view hands one.

    :param bundles: Each aspect's evidence, in the campaign's order.
    :return: The labels; none where no arm on any aspect was priced.
    """
    return [
        bundle.aspect
        for bundle in bundles
        if any(board.test_cost_usd is not None or board.reply_cost_usd is not None for board in bundle.scoreboard)
    ]


def setup_disclosure(
    kind: Literal["latency", "settings", "cost", "aa"],
    bundle: AnalysisContextBundle,
    arm: Callable[[str], str],
    *,
    forms: PageForms,
) -> DisclosureBlock | None:
    """An aspect's own methods line stating a disclosure in full: the bundle's sentence, verbatim, and for latency the
    arms it holds for where it does not hold for every arm; for cost, where any arm was priced, that each cost figure
    is its runs' provider routing's; None where it does not hold.

    :param kind: Which disclosure.
    :param bundle: The aspect's evidence.
    :param arm: An arm's name on the page, by its variant key.
    :param forms: The page's forms, which print the counts a stored sentence holds.
    :return: The line, folded in the methods' disclosures, or None.
    """
    text = _setup_detail(kind, bundle, arm, forms)
    if text is None:
        return None
    return DisclosureBlock(
        section="methods", source=_SETUP_SOURCES[kind], text=text, fold="Disclosures", anchor=_SETUP_ANCHORS[kind]
    )


def calibration_blocks(bundle: AnalysisContextBundle, arm: Callable[[str], str] | None = None) -> list[ReportBlock]:
    """An aspect's own line on where each judge stands against people, in what was not tested: each judge not yet
    calibrated and what to do next, the detail its first screen's caveat line points at, and each claims judge as its
    claim read's check left it; nothing where every rubric judge is calibrated or has met or missed its criterion and
    no claim criterion was read.

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key, as the page does; None names it by its variant.
    :return: The line, or nothing.
    """
    said = calibration_sentences(bundle, arm)
    if not said:
        return []
    return [
        DisclosureBlock(
            section="not_tested",
            source="calibration",
            text=" ".join(said),
            term="calibrated",
            anchor=_SETUP_ANCHORS["judge"],
        )
    ]


def calibration_sentences(bundle: AnalysisContextBundle, arm: Callable[[str], str] | None = None) -> list[str]:
    """Where each judge stands against people, as a state and its next step, never as a failure: each rubric judge not
    yet calibrated, then each claim criterion's judge in the state its claim read's check left it in (calibrated, not
    met, not yet decided, or with no read at all), with the arms a lean test could not read.

    A new judge has no labels, so on a first campaign this is said on every report: where the judge stands and what
    to do next, one sentence per judge and state, every dimension it holds for named once.

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key, as the surface does; None names it by its variant.
    :return: The sentences.
    """
    return _rubric_sentences(bundle) + [said for said, _ in _claim_calibration_sentences(bundle, arm)]


def _directional_sentences(bundle: AnalysisContextBundle, arm: Callable[[str], str] | None = None) -> list[str]:
    """The calibration sentences that leave a judge's readings directional: every one but a claims judge's met check,
    and the arms its lean test could not read, which say what holds rather than what is still to do."""
    return _rubric_sentences(bundle) + [
        said for said, directional in _claim_calibration_sentences(bundle, arm) if directional
    ]


def _rubric_sentences(bundle: AnalysisContextBundle) -> list[str]:
    """Each rubric judge not yet calibrated against people's labels, by judge and state.

    The page is built from what is stored with the runs, so where it holds no label it says that, never that nobody
    checked the judge: a quick eval's labels file (``Judge(labels=)``) is read in its call and not stored (#1254).
    """
    by_judge: dict[tuple[str, str, str], list[str]] = {}
    for tier in bundle.judge_evidence_tiers:
        criterion = tier.calibration
        if tier.tier == "calibrated" or criterion.state in ("met", "not_met"):
            continue
        more = f"Rate about {criterion.results_needed or criterion.min_results} of its outputs to calibrate it."
        if criterion.n == 0:
            state = "is uncalibrated"
            why = "no human labels are stored with its runs"
            more = f"Labels read from a file are not stored. {more}"
        else:
            state = "is not yet calibrated"
            agreed = "" if criterion.agreed is None else f" (the judge agreed on {criterion.agreed} of {criterion.n})"
            why = f"too few human labels so far{agreed}"
            if criterion.one_verdict:
                why = f"people or the judge gave every answer the same score{agreed}"
                more = "Rate outputs that should score differently to calibrate it."
        dims = by_judge.setdefault((f"Judge {tier.judge_model or 'an unnamed judge'} {state}", why, more), [])
        # A unit dimension's says so: the same dimension asked of whole outputs is calibrated apart.
        dim = judged_name(tier.rubric_dim) + (" (each unit)" if tier.per_unit else "")
        if dim not in dims:
            dims.append(dim)
    return [
        f"{judge} on {', '.join(dims)}: {why}, so its scores are directional. {more}"
        for (judge, why, more), dims in by_judge.items()
    ]


#: What a claim read's check against people names each question it asked by.
_QUESTION_WORDS: Final[dict[str, str]] = {"true": "truth", "grounded": "groundedness", "is_claim": "what is a claim"}

#: Each state a claim read's check can leave a question in, worded as a rubric judge's calibration is: the state, why,
#: and whether the readings stay directional.
_CHECK_WORDS: Final[dict[str, tuple[str, str, bool]]] = {
    "met": ("is calibrated", "people's checks of its claim verdicts met the calibration bar", False),
    "not_met": (
        "is not calibrated",
        "people's checks of its claim verdicts fell short of the calibration bar, so its readings are directional",
        True,
    ),
    "undecided": (
        "is not yet calibrated",
        "too few of its claim verdicts checked by people so far to decide, so its readings are directional",
        True,
    ),
    "insufficient": (
        "is not yet calibrated",
        "too few of its claim verdicts checked by people so far to decide, so its readings are directional",
        True,
    ),
}


#: Said of a claims judge whose groundedness no claim read has checked: the grounded share is the grader's own
#: judgement that the text it cites supports a claim (code checks a citation's provenance, never its support), so it
#: screens until people check that judgement (owner, 2026-12-11, provenance only).
_SUPPORT_SCREEN: Final = (
    "Its grounded share is its own judgement that the text it cites supports each claim, which code does not check, so "
    "it reads as a screen until a claim read closes on it."
)


def _claim_calibration_sentences(
    bundle: AnalysisContextBundle, arm: Callable[[str], str] | None = None
) -> list[tuple[str, bool]]:
    """Each claim criterion's judge as its check against people left it, in a rubric dimension's words, each sentence
    with whether it leaves the readings directional. A criterion its campaign has a closed claim read of
    (``AnalysisContextBundle.claim_checks``) is said in that read's state, question by question: calibrated (met), not
    calibrated (not met), or not yet calibrated (undecided, or too little to decide), and each question whose lean test
    could not read some arm names those arms. One with no closed read is uncalibrated: no person has checked its
    verdicts. People check a claims judge's verdicts, never its scores, so no count of labels to rate is named. A
    criterion with a grounded share whose groundedness no closed read asked about says that share is the grader's own
    judgement of support, a screen until a claim read closes on it.

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key, as the surface does; None names it by its variant.
    :return: The sentences, criterion by criterion in name order; none where no claim criterion was read.
    """
    criteria = sorted({measure.instrument for measure in bundle.judged_measures if measure.instrument is not None})
    if not criteria:
        return []
    judges = list(dict.fromkeys(level.judge_model for level in bundle.judge_change.levels)) or ["an unnamed judge"]
    judge = " and ".join(judges)
    checks = {check.criterion: check for check in bundle.claim_checks}
    claimed = {measure.name for measure in bundle.judged_measures if measure.instrument is not None}
    variants = arm_names(bundle.variant_index)
    name = arm if arm is not None else (lambda key: variants.get(key) or key)
    said: list[tuple[str, bool]] = []
    for criterion in criteria:
        check = checks.get(criterion)
        screen = f"{criterion}_grounded_share" in claimed
        if check is None or not check.questions:
            said.append(
                (
                    f"Judge {judge} is uncalibrated on {criterion}: no person has checked its claim verdicts yet, so "
                    "its readings are directional." + (f" {_SUPPORT_SCREEN}" if screen else ""),
                    True,
                )
            )
            continue
        by_result: dict[str, list[str]] = {}
        for question in check.questions:
            by_result.setdefault(question.result, []).append(_QUESTION_WORDS.get(question.question, question.question))
        for result in ("met", "not_met", "undecided", "insufficient"):
            if result not in by_result:
                continue
            state, why, directional = _CHECK_WORDS[result]
            on = " and ".join(by_result[result])
            said.append(
                (f"Judge {judge} {state} on {criterion} {on}: {why} (claim read {check.read_id}).", directional)
            )
        if screen and not any(question.question == "grounded" for question in check.questions):
            # A read that asked truth alone leaves the grader's judgement of support unchecked.
            said.append(
                (
                    f"No claim read on {criterion} has asked whether the cited text supports a claim. "
                    f"{_SUPPORT_SCREEN}",
                    True,
                )
            )
        for question in check.questions:
            if question.lean_untested:
                arms = ", ".join(name(key) for key in question.lean_untested)
                words = _QUESTION_WORDS.get(question.question, question.question)
                said.append(
                    (
                        f"Its lean across arms on {criterion} {words} was not tested on {arms}: too few answered "
                        "claims there.",
                        False,
                    )
                )
    return said


def _setup_detail(
    kind: _SetupKind, bundle: AnalysisContextBundle, arm: Callable[[str], str], forms: PageForms
) -> str | None:
    """A disclosure's detail as every surface states it: the bundle's own sentence, verbatim (the request settings'
    names the role and what was sent against what was asked), and for latency the arms it holds for, where it does
    not hold for every arm; each judge's state and next step; the cost's routing, where any arm was priced."""
    if kind == "settings":
        return _settings_in_words(forms.stored_counts((bundle.request_settings_disclosure or "").strip())) or None
    if kind == "judge":
        return " ".join(_directional_sentences(bundle, arm)) or None
    if kind == "judge_checked":
        # A claims judge's met check, and the arms a lean test could not read: what holds, said beside what is still
        # to do, so the page names every judge's state.
        checked = [said for said, directional in _claim_calibration_sentences(bundle, arm) if not directional]
        return " ".join(checked) or None
    if kind == "cost":
        return COST_ROUTING_CAVEAT if priced_aspects([bundle]) else None
    if kind == "aa":
        return " ".join(aa_sentences(bundle, arm)) or None
    sentence = reader_latency_sentence((bundle.latency_contended or "").strip())
    if not sentence:
        return None
    keys = sorted({cell.variant_key for cell in bundle.latency_contended_cells})
    if not keys or set(keys) >= {board.variant_key for board in bundle.scoreboard}:
        return sentence
    return f"{sentence} Read under concurrency: {'; '.join(arm(key) for key in keys)}."


#: A stored sentence's request settings as the engine quotes them (``{max_tokens=10240, reasoning_effort=high,
#: strict}``), and the field its reports name them by.
_SETTINGS_PHRASE = re.compile(r"\{([^{}]*=[^{}]*)\}")
_SETTINGS_FIELD = " (sent_settings)"

#: Each quoted setting as a sentence says it.
_SETTING_WORDS = {
    "max_tokens": "max tokens",
    "reasoning_effort": "reasoning effort",
    "reasoning_max_tokens": "reasoning max tokens",
}


def _settings_in_words(sentence: str) -> str:
    """A stored request-settings sentence as a page prints it: each quoted set of settings in words (``max tokens
    10240, reasoning max tokens 8192, strict output``), never ``key=value``, and no field name. The stored sentence
    stays as frozen; only its printing changes."""

    def words(match: re.Match[str]) -> str:
        said = []
        for part in match.group(1).split(", "):
            key, equals, value = part.partition("=")
            if equals:
                said.append(f"{_SETTING_WORDS.get(key, key.replace('_', ' '))} {value}")
            else:
                said.append({"strict": "strict output", "not strict": "no strict output"}.get(part, part))
        return f"({', '.join(said)})"

    return _SETTINGS_PHRASE.sub(words, sentence).replace(_SETTINGS_FIELD, "")


def provenance_blocks(
    bundles: Sequence[AnalysisContextBundle], labels: Mapping[str, str], *, names: AspectNames, forms: PageForms
) -> list[ReportBlock]:
    """A campaign's Design & provenance section: each criterion set after its readings were visible, with when and on
    which aspects, then each report-wide disclosure in full with the aspects it holds on (results with no ordered
    time, latency, request settings, each judge not yet calibrated, cost as routed); nothing where none holds.

    :param bundles: Each aspect's evidence, in the campaign's order.
    :param labels: The campaign's label for each arm, by variant key, which the detail names arms by.
    :param names: What the page calls each aspect, and where each one's fold is, which a cell of one aspect links.
    :param forms: The page's forms, which state each floor's margin, the counts a stored sentence holds, and a count a
        detail states (results with no ordered time).
    :return: The tables, each only where it has a row.
    """

    def aspects(held: Sequence[str]) -> TableCell:
        # One aspect's cell links its fold; a list of several links none, since a cell links one place.
        ref = names.folds.get(held[0]) if len(held) == 1 else None
        return TableCell(value=_aspects_cell([names(label) for label in held], len(bundles)), ref=ref)

    blocks = _criteria_table(bundles, section="provenance", cell=aspects, forms=forms)
    setup: dict[tuple[str, str | int], list[str]] = {}
    if untimed := [bundle for bundle in bundles if bundle.reading_scope.untimed_results]:
        count = sum(bundle.reading_scope.untimed_results for bundle in untimed)
        setup[("results with no ordered time", count)] = [bundle.aspect for bundle in untimed]
    for kind, what in _SETUP_NAMES:
        for bundle in bundles:
            if (detail := _setup_detail(kind, bundle, _namer(named_arms(bundle, labels)), forms)) is not None:
                setup.setdefault((what, detail), []).append(bundle.aspect)
    if setup:
        # A disclosure's name is its row's label, so it starts with a capital as every row label does.
        rows = [
            {"setup": TableCell(value=_label(what)), "detail": forms.count_cell(detail), "aspects": aspects(held)}
            for (what, detail), held in setup.items()
        ]
        blocks.append(
            TableBlock(
                section="provenance",
                name="test_setup",
                title="Test setup",
                columns=[
                    TableColumn(key="setup", header="Disclosure"),
                    TableColumn(key="detail", header="Detail"),
                    TableColumn(key="aspects", header="Aspects", term="aspect"),
                ],
                rows=rows,
                order=(
                    "results with no ordered time, latency, request settings, the judge, then cost; aspects saying one "
                    "alike share it"
                ),
                total_rows=len(rows),
            )
        )
    return blocks


def _label(words: str) -> str:
    """A row's label as a table prints it: its words, starting with a capital (``Latency read under concurrency``,
    ``Aspect; control; margin``); each starts with a word of code's, never a name or an expression."""
    return label_case(words)


def _namer(named: Mapping[str, ArmName]) -> Callable[[str], str]:
    """An arm's name by its variant key, as the aspect's fold names it; an arm it does not name by its digest."""
    return lambda key: named[key].label if key in named else short_digest(key)


def aspect_provenance_blocks(bundle: AnalysisContextBundle, *, forms: PageForms) -> list[ReportBlock]:
    """An aspect's own page's statement of each criterion set after its readings were visible, and when, in its
    methods: the detail its first screen's one line on them points at.

    :param bundle: The aspect's evidence.
    :param forms: The page's forms, which state each floor's margin.
    :return: The table, or nothing where every criterion came before its readings.
    """
    names = AspectNames.of([bundle])
    return _criteria_table(
        [bundle],
        section="methods",
        cell=lambda held: TableCell(value=_aspects_cell([names(label) for label in held], 1)),
        forms=forms,
    )


def _criteria_table(
    bundles: Sequence[AnalysisContextBundle],
    *,
    section: ReportSection,
    cell: Callable[[Sequence[str]], TableCell],
    forms: PageForms,
) -> list[ReportBlock]:
    """Each criterion set late, one row per criterion and time with the aspects whose results existed then, the
    aspects by label for ``cell`` to name and link."""
    groups: dict[tuple[CriterionKind, str, str | None], list[str]] = {}
    for bundle in bundles:
        for late in bundle.reading_scope.late_criteria:
            key = (late.criterion, _criterion_words(bundle, late, forms), late.page_date())
            groups.setdefault(key, []).append(bundle.aspect)
    if not groups:
        return []
    # Criteria set at one time on the same aspects share a row, each named once in the order declared.
    merged: dict[tuple[str | None, tuple[str, ...]], list[str]] = {}
    for (kind, what, at), held in groups.items():
        merged.setdefault((at, tuple(held)), []).append(_criterion_noun(kind, what))
    # One criterion's words may hold a comma (a measure's name), so a row's criteria are set apart by semicolons; the
    # row's label starts with a capital as every row label does.
    rows = [
        {
            "criterion": TableCell(value=_label("; ".join(nouns))),
            "set_on": TableCell(value=at or "not recorded"),
            "aspects": cell(list(held)),
        }
        for (at, held), nouns in merged.items()
    ]
    return [
        TableBlock(
            section=section,
            name="criteria_set",
            title="Criteria set late",
            columns=[
                TableColumn(key="criterion", header="Criterion"),
                TableColumn(key="set_on", header="Set on"),
                TableColumn(key="aspects", header="Results existed on"),
            ],
            rows=rows,
            order=(
                "each criterion as the aspects declare it, in the campaign's order; those set at one time on the same "
                "aspects share a row"
            ),
            total_rows=len(rows),
        )
    ]


def for_the_campaign(report: Report, *, alone: bool = False) -> Report:
    """An aspect's own page as its fold on a campaign's page lays it out: without the report-wide disclosures the
    campaign states once for every aspect, found by the marks they carry (each caveat line's id, each full test-setup
    line's id, each provenance table's name), never by their words.

    A fold laid out ``alone``, without the campaign's own blocks (a report document's evidence record, which is the
    folds and the glossary), keeps its judge's calibration line (``setup-judge``): no other line on that page names
    the judge, its dimensions or how many of its outputs to rate.

    :param report: The aspect's own page.
    :param alone: Whether the fold is laid out without the campaign's own blocks.
    :return: The page without them.
    """
    marks = {LUCK_ANCHOR, _SHOWN_ANCHOR, RANGE_LEVEL_ANCHOR, *_CAVEAT_ANCHORS.values(), *_SETUP_ANCHORS.values()} - (
        {_SETUP_ANCHORS["judge"]} if alone else set()
    )
    kept = [
        block
        for block in report.blocks
        if not (isinstance(block, DisclosureBlock) and block.anchor in marks)
        and not (isinstance(block, TableBlock) and block.name in _PROVENANCE_TABLES)
    ]
    return report.model_copy(update={"blocks": kept})


def _aspects_cell(names: Sequence[str], total: int) -> str:
    """The aspects a row holds on, as its cell lists them: ``every aspect`` where it holds on all of several."""
    return "every aspect" if total > 1 and len(names) == total else listed(names)


def _criterion_words(bundle: AnalysisContextBundle, late: LateCriterion, forms: PageForms) -> str:
    """Which criterion of its kind ``late`` is, as a row names it: a bar by its measure, a primary reading as its
    design names it (a measure by its name), a guardrail by its dimension, a floor by what it says, in the page's
    forms."""
    if late.criterion == "bar" and late.name is not None:
        return measure_name_of(bundle, late.name)
    if late.criterion == "primary_reading" and late.name is not None:
        return measure_name_of(bundle, late.name) if late.name in bundle.measure_catalog else late.name
    if late.criterion == "guardrail" and late.name is not None:
        return judged_name(late.name)
    if late.criterion == "floor" and bundle.declared is not None:
        floor = next((floor for floor in bundle.declared.floors if floor.key == late.name), None)
        if floor is not None:
            return forms.said(floor_statement(floor.clause, candidate="the arm", check_names=bundle.named_checks()))
    return late.name or ""


def _criterion_noun(kind: CriterionKind, what: str) -> str:
    """A criterion as its row names it: ``aspect``, ``control``, ``margin``, ``bar on cost``, ``primary reading
    accuracy``, ``guardrail margin on tone``, ``floor that no pass rate drops by more than 10 points``."""
    if kind == "pass_rule":
        return "what counts as a pass"
    if kind in ("aspect", "control", "margin") or not what:
        return kind
    return {
        "bar": f"bar on {what}",
        "primary_reading": f"primary reading {what}",
        "guardrail": f"guardrail margin on {what}",
        "floor": f"floor that {what}",
    }[kind]
