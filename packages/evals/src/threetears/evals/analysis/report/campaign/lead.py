"""A campaign page's first lines where it compares more than one reading: what is shown, a line for each version.

One version on one aspect is one sentence, which :mod:`.page` writes. Several in turn are a paragraph no reader can take
in, so here a version's readings are gathered into one line: what it is shown to be and on which aspects, in bold, then
each figure that rests on, the control's level first. A likely gap has its line too, said to be not shown, since a reader
told only that nothing else is shown would miss a version that is likely worse. What is not shown is left to the table
under the lead, and one line says so.

How many comparisons a luck figure is read among is not said here: the line under the lead that explains luck says it,
once (:func:`~.provenance.luck_blocks`). A quick comparison's reading keeps the sentences its print says, a line each.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Final, Literal

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.bundle.trials import holds_a_check, pass_count
from threetears.evals.analysis.campaign_readings import AspectReading, CampaignReadings, PairReading
from threetears.evals.analysis.completeness import bundle_has_no_verdict
from threetears.evals.analysis.report.aspect.common import case_namer
from threetears.evals.analysis.report.aspect.contrasts import (
    ContrastStanding,
    aspect_verdict,
    contrast_advice,
    contrast_evidence,
    contrast_lead,
    contrast_standing,
)
from threetears.evals.analysis.report.campaign.common import ANSWERED_WORDS, rate_words
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.report.campaign.scorecard import (
    ASK_AGAIN,
    aspect_shows,
    marked_lead,
    next_steps,
    pair_held,
    pair_levels,
    pair_luck,
    pairs_past_plan,
    row_held,
    row_levels,
    row_luck,
    row_past_plan,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import ChangeLuck
from threetears.evals.analysis.report.luck_words import (
    LEAD,
    NO_WORSE,
    Withheld,
    accepted_words,
    luck_aside,
    luck_way,
    not_judged,
)
from threetears.evals.analysis.report.model import DisclosureBlock, Report, ReportBlock, Verdict
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.verdict import (
    VerdictLine,
    advised_verdicts,
    answered_sentences,
    arms_tie_on_pass_rate,
    graded_contrast,
    led_sentences,
    led_verdicts,
    ungraded_sentences,
)
from threetears.evals.analysis.style import EVIDENCE_TERM, LUCK_TERM, UNDECIDED_TERM, as_sentence
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import Aspect

__all__ = ["NOTHING_ELSE", "aspect_line", "compares_several", "version_lead"]

#: What closes the lines where some reading is not shown.
NOTHING_ELSE: Final = "Nothing else is shown; see the table."


@dataclass(frozen=True)
class _ToldReading:
    """One version's reading on one aspect, as its line says it.

    :ivar arm: The version, as the page names it.
    :ivar against: What it is read against.
    :ivar aspect: What the page calls the aspect; empty on a page of one.
    :ivar shows: ``shown`` better or worse, ``inside`` the margin the campaign accepts, a ``likely`` gap that is not
        shown, or None for anything else.
    :ivar better: Which way it runs; of one inside the margin, whether it is not shown worse all the same.
    :ivar margin: The margin's size, where it is inside one whose size a sentence can say; else empty.
    :ivar in_points: Whether that size is in points.
    :ivar lead: Whether the campaign's question is not asked of it.
    :ivar measure: The reading's name.
    :ivar levels: The figure it moved from, and to.
    :ivar luck: Its luck, as a bracket says it; empty where none is said.
    :ivar added: What its table's words add to the decision, in a bracket; empty for nothing.
    :ivar unread: Why trials nobody read keep it from being said more strongly; empty where they do not.
    """

    arm: str
    against: str
    aspect: str
    shows: Literal["shown", "inside", "likely"] | None
    better: bool = True
    margin: str = ""
    in_points: bool = True
    lead: bool = False
    measure: str = ""
    levels: tuple[str, str] | None = None
    luck: str = ""
    added: str = ""
    unread: str = ""

    @property
    def came_to(self) -> tuple[object, ...]:
        """What it shares with every other reading one clause can say it with, the strongest first."""
        rank = ("shown", "inside", "likely").index(self.shows) if self.shows is not None else 3
        return rank, self.shows, self.better, self.margin, self.in_points, self.lead

    def clause(self, than: str, on: str) -> str:
        """What it comes to, the version left to the line.

        :param than: What it is read against; empty where the line has said it.
        :param on: The aspects it comes to this on, opening on its space.
        """
        beyond = f"{f' than {than}' if than else ''}{on}"
        if self.shows == "inside" and self.margin:
            said = accepted_words(self.margin, worse=not self.better, points=self.in_points, than=beyond)
        elif self.shows == "inside":
            # A margin the measure declares, and not the campaign, has no size a sentence says.
            said = f"{'' if self.better else f'shown worse{beyond}, but '}{NO_WORSE}{on if self.better else ''}"
        else:
            shown, _, after = luck_way(
                "shown" if self.shows == "shown" else "likely", "better" if self.better else "worse"
            ).partition(",")
            said = f"{shown}{beyond}{f',{after}' if after else ''}"
        return f"{said}, {LEAD}" if self.lead else said


@dataclass
class _Lines:
    """What the lines are built from, aspect by aspect.

    :ivar readings: Every reading a line may gather.
    :ivar unshown: Whether an aspect holds arms no reading of which can be shown, as every one ties.
    :ivar margined: Whether any reading is held to a margin.
    :ivar kept: The lines said whole, each with its decisions.
    :ivar held: Why some are not judged, each reason with the versions it is said of by aspect.
    :ivar spent: Whether one of those reasons is a plan with no read left.
    :ivar notes: What is said of trials not read, after everything else.
    :ivar ungraded: The trials nothing graded, and all that ran, over every aspect.
    :ivar steps: The likely rows, whose cases to settle them are said.
    :ivar undecided: Whether a line said whole leaves two versions undecided.
    :ivar graded: Whether one grades the evidence of such a reading instead.
    :ivar by_luck: Whether one says a decision by its luck.
    """

    readings: list[_ToldReading] = field(default_factory=list)
    unshown: bool = False
    margined: bool = False
    kept: list[tuple[str, list[str]]] = field(default_factory=list)
    held: dict[tuple[str, str], dict[str, list[str]]] = field(default_factory=dict)
    spent: bool = False
    notes: list[str] = field(default_factory=list)
    ungraded: tuple[int, int] = (0, 0)
    steps: list[tuple[AspectReading, ChangeLuck | None, AnalysisContextBundle, str]] = field(default_factory=list)
    undecided: bool = False
    graded: bool = False
    by_luck: bool = False

    def hold(self, who: str, aspect: str, held: Withheld, past_plan: tuple[int, int] | None) -> None:
        """Say that nothing is claimed of a reading, and why; past its plan, which read this is."""
        why = f" ({held.why})" if past_plan is None else f": this is read {past_plan[0]} of a plan of {past_plan[1]}"
        self.held.setdefault((f" {held.head}", why), {}).setdefault(who, []).append(aspect)
        self.spent = self.spent or past_plan is not None

    def hold_pairs(self, aspect: str, past_plan: tuple[int, int]) -> None:
        """Say once that no two versions of an aspect are judged, its plan being spent."""
        why = f", since this is read {past_plan[0]} of a plan of {past_plan[1]}"
        self.held.setdefault(("", why), {}).setdefault("No pair is judged", []).append(aspect)
        self.spent = True


def compares_several(campaign: EvalCampaign, readings: CampaignReadings) -> bool:
    """Whether the page compares versions on more than one reading, so that its lead is lines and not a sentence.

    :param campaign: The campaign.
    :param readings: What code read off it.
    :return: Whether it does.
    """
    return readings.kind != "measurement" and (len(campaign.aspects) > 1 or len(readings.arm_labels()) > 2)


def aspect_line(
    aspect: Aspect, readings: CampaignReadings, report: Report, aspect_forms: Mapping[str, PageForms]
) -> VerdictLine:
    """The aspect's own verdict line, as its page and the quick print say it (:func:`aspect_verdict`): over its graders'
    order, each arm by the campaign's label, in the forms its page was built in."""
    return aspect_verdict(
        report.bundle,
        measure_order=aspect.design.measure_order if aspect.design is not None else [],
        arm_labels=readings.arm_labels(),
        forms=aspect_forms.get(aspect.label),
    )


def version_lead(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
    aspect_forms: Mapping[str, PageForms],
    tone: Literal["decided", "open", "failed", "summary"],
) -> list[ReportBlock]:
    """The page's lead where it compares more than one reading (:func:`compares_several`), on the reading each aspect
    leads on, as the one sentence chooses it.

    :param campaign: The campaign.
    :param readings: What code read off it.
    :param reports: Each aspect's own page, by its label.
    :param names: What the page calls each aspect.
    :param forms: The page's forms.
    :param aspect_forms: The forms each aspect's own page was built in, by its label.
    :param tone: What kind of verdict the lines are.
    :return: One block, a line of its text for each line of the lead; nothing where no aspect has a verdict.
    """
    lines = _Lines()
    asked = bool(campaign.question.strip())
    several = len(campaign.aspects) > 1
    for aspect in campaign.aspects:
        report = reports[aspect.label]
        if bundle_has_no_verdict(report.bundle):
            # The page opened on what stopped its run.
            continue
        name = names(aspect.label) if several else ""
        answered_said = _read_aspect(
            lines, aspect, readings, report, name=name, asked=asked, forms=forms, aspect_forms=aspect_forms
        )
        _note_unread(lines, readings, report.bundle, aspect.label, name=name, answered_said=answered_said)

    laid = _laid(lines, readings, forms)
    if not laid:
        return []
    text = "\n".join(" ".join(line.split()) for line, _ in laid)
    decisions = [" ".join(decision.split()) for _, said in laid for decision in said]
    by_luck = lines.by_luck or any(one.luck for one in lines.readings if one.shows is not None)
    term = LUCK_TERM if by_luck else UNDECIDED_TERM if lines.undecided else EVIDENCE_TERM if lines.graded else None
    return [
        DisclosureBlock(
            section="answer",
            source="verdict",
            text=text,
            tone=tone,
            term=term,
            emphasis=DisclosureBlock.code_emphasis(text, decisions),
        )
    ]


def _read_aspect(
    lines: _Lines,
    aspect: Aspect,
    readings: CampaignReadings,
    report: Report,
    *,
    name: str,
    asked: bool,
    forms: PageForms,
    aspect_forms: Mapping[str, PageForms],
) -> bool:
    """Put what the page leads on for one aspect into the lines.

    :return: Whether it said how many trials each arm answered, where nothing graded can fail one.
    """
    bundle, own = report.bundle, aspect_forms.get(aspect.label)
    order = aspect.design.measure_order if aspect.design is not None else []
    on = f" on {name}" if name else ""
    fixed = advised_verdicts(bundle, report.verdicts, order)
    advised = contrast_advice(bundle, forms=own, on=on)(fixed) if fixed else None
    if led := led_verdicts(bundle, report.verdicts, order):
        if advised is None and not any(graded_contrast(bundle, verdict) for verdict in led):
            standing = contrast_standing(bundle, forms=own)
            for verdict in led:
                _read_verdict(lines, verdict, standing(verdict), name=name, asked=asked)
            return False
        led_as = partial(
            led_sentences, bundle, report.verdicts, order, asked=asked, on=on, words=contrast_lead(bundle, forms=own)
        )
        said = led_as(evidence=contrast_evidence(bundle, forms=own))
        decided = [decision.removesuffix(".") for decision in led_as()]
        if advised is not None:
            # What to do opens the aspect's own lines, as it opens its page and the print.
            said[0] = f"{advised.said} {said[0]}"
        lines.kept += [(line, [decision]) for line, decision in zip(said, decided, strict=True)]
        waits = [verdict for verdict in led if verdict.outcome == "not_separated"]
        lines.graded = lines.graded or any(graded_contrast(bundle, verdict) for verdict in waits)
        lines.undecided = lines.undecided or not all(graded_contrast(bundle, verdict) for verdict in waits)
        lines.by_luck = lines.by_luck or any(
            verdict.luck is not None and not graded_contrast(bundle, verdict) for verdict in led
        )
        return False
    rows = readings.on_aspect(aspect.label)
    pairs = [pair for pair in readings.pairs if pair.aspect == aspect.label]
    tied = arms_tie_on_pass_rate(bundle)
    if pairs and (past_plan := pairs_past_plan(bundle)) is not None:
        lines.hold_pairs(name, past_plan)
        return False
    if tied and name and readings.kind == "choice":
        # The table has the tie; that every version did alike is no finding.
        lines.unshown = True
        return False
    if (tied and readings.kind != "choice") or not (holds_a_check(bundle) or rows or pairs):
        line = aspect_line(aspect, readings, report, aspect_forms)
        if tied and name and line.undecided:
            lines.unshown = True
            return False
        opened = f"On {name}: " if name else ""
        decisions = [as_sentence(one) if index == 0 else one for index, one in enumerate(line.decisions)]
        lines.kept.append((f"{opened}{as_sentence(line.lead or line.text)}", decisions))
        lines.undecided = lines.undecided or line.undecided
        lines.graded = lines.graded or line.graded
        lines.by_luck = lines.by_luck or line.by_luck
        return not tied
    if rows:
        for row in rows:
            _read_row(lines, row, readings, bundle, name=name, asked=asked, forms=forms)
        return rate_words([bundle]) is ANSWERED_WORDS
    if pairs and not tied:
        for pair in pairs:
            _read_pair(lines, pair, readings, bundle, name=name, forms=forms)
        return False
    shows = aspect_shows(readings, aspect.label, bundle=bundle)
    decision = f"On {name}, {shows}" if name else as_sentence(shows)
    lines.kept.append((f"{decision}.", [decision]))
    lines.undecided = lines.undecided or tied
    return False


def _read_verdict(lines: _Lines, verdict: Verdict, standing: ContrastStanding, *, name: str, asked: bool) -> None:
    """Put a grader's reading an aspect leads on into the lines."""
    held = not_judged("spent" if verdict.past_plan is not None else standing.withheld)
    if held is not None:
        lines.hold(verdict.arm, name, held, verdict.past_plan)
        return
    luck = standing.luck
    likely = verdict.outcome == "not_separated" and _likely(luck)
    shows: Literal["shown", "inside", "likely"] | None = (
        "shown"
        if verdict.outcome in ("improved", "regressed")
        else "inside"
        if verdict.outcome == "equivalent"
        else "likely"
        if likely
        else None
    )
    better = (
        bool(luck is not None and luck.better)
        if likely
        else not verdict.shown_worse
        if shows == "inside"
        else verdict.outcome == "improved"
    )
    lines.margined = lines.margined or verdict.margin is not None
    _add(
        lines,
        _ToldReading(
            arm=verdict.arm,
            against=verdict.control or "",
            aspect=name,
            shows=shows,
            better=better,
            margin=standing.margin,
            in_points=standing.in_points,
            lead=asked and verdict.aspect is None,
            measure=verdict.heading,
            levels=standing.levels,
            added=standing.added,
        ),
        luck,
    )


def _read_row(
    lines: _Lines,
    row: AspectReading,
    readings: CampaignReadings,
    bundle: AnalysisContextBundle,
    *,
    name: str,
    asked: bool,
    forms: PageForms,
) -> None:
    """Put a version's pass rate on an aspect into the lines."""
    if (held := row_held(row, bundle, readings.control)) is not None:
        lines.hold(row.arm_label, name, held, row_past_plan(row, bundle, readings.control))
        return
    luck = row_luck(row, bundle, readings.control)
    likely = row.reading == "unclear" and _likely(luck)
    inside = row.reading == "within_margin" or (row.reading == "worse" and row.within_margin)
    shows: Literal["shown", "inside", "likely"] | None = (
        "inside" if inside else "likely" if likely else "shown" if row.reading in ("better", "worse") else None
    )
    lines.margined = lines.margined or row.margin is not None
    if likely:
        lines.steps.append((row, luck, bundle, f" on {name}" if name else ""))
    _add(
        lines,
        _ToldReading(
            arm=row.arm_label,
            against=readings.control_label or "",
            aspect=name,
            shows=shows,
            better=row.reading != "worse" if inside else row.change > 0,
            margin="" if row.margin is None else forms.declared(row.margin).text,
            lead=asked and bool(marked_lead(row, luck)),
            measure=rate_words([bundle]).heading,
            # A level the page does not print is not asked of its forms.
            levels=row_levels(row, bundle, readings.control, forms) if shows is not None else None,
        ),
        luck,
    )


def _read_pair(
    lines: _Lines,
    pair: PairReading,
    readings: CampaignReadings,
    bundle: AnalysisContextBundle,
    *,
    name: str,
    forms: PageForms,
) -> None:
    """Put two versions compared with no control into the lines, on the line of the one that is ahead."""
    if (held := pair_held(pair, bundle)) is not None:
        lines.hold(f"{pair.first_label} against {pair.second_label}", name, held, None)
        return
    luck = pair_luck(pair, readings, bundle)
    likely = pair.ahead is None and _likely(luck)
    first = pair.ahead == pair.first if pair.ahead is not None else pair.change >= 0
    shows: Literal["shown", "likely"] | None = "shown" if pair.ahead is not None else "likely" if likely else None
    levels = pair_levels(pair, forms) if shows is not None else None
    _add(
        lines,
        _ToldReading(
            arm=pair.first_label if first else pair.second_label,
            against=pair.second_label if first else pair.first_label,
            aspect=name,
            shows=shows,
            measure=rate_words([bundle]).heading,
            # From the other version's rate to its own.
            levels=(levels[1], levels[0]) if first and levels is not None else levels,
        ),
        luck,
    )


def _likely(luck: ChangeLuck | None) -> bool:
    """Whether an uncalled gap is one a page calls likely."""
    return luck is not None and luck.band == "likely" and not luck.undecided


def _add(lines: _Lines, reading: _ToldReading, luck: ChangeLuck | None) -> None:
    """Add a reading that is judged, with its luck where its line states one, and why trials nobody read hold it back."""
    if luck is None:
        lines.readings.append(reading)
        return
    # The margin's own test decides one that is only inside it, so the luck of its gap is the table's.
    by_margin = reading.shows == "inside" and reading.better
    said = "" if luck.silent or by_margin else luck_aside(luck.luck, over=luck.over)
    unread = luck.unknown_said(reading.arm, reading.against) or ""
    if unread and reading.shows is None:
        lines.notes.append(f"{f'On {reading.aspect}: ' if reading.aspect else ''}{unread}.")
    lines.readings.append(replace(reading, luck=said, unread="" if reading.shows is None else unread))


def _note_unread(
    lines: _Lines,
    readings: CampaignReadings,
    bundle: AnalysisContextBundle,
    label: str,
    *,
    name: str,
    answered_said: bool,
) -> None:
    """Say which trials an aspect's figures leave out: those nothing graded, counted for the whole page unless a version
    has none graded or is ahead by them, and those an arm did not answer."""
    labels = readings.arm_labels()

    def arm(key: str) -> str:
        return labels.get(key, key)

    ahead = [
        (pair.ahead, pair.second if pair.ahead == pair.first else pair.first)
        for pair in readings.pairs
        if pair.aspect == label and pair.ahead is not None
    ]
    said = ungraded_sentences(bundle, arm, case_namer(bundle), ahead=ahead, counted=False)
    counts = [pass_count(bundle, board) for board in bundle.scoreboard]
    ungraded, ran = lines.ungraded
    lines.ungraded = (ungraded + sum(one.ungraded for one in counts), ran + sum(one.ran for one in counts))
    if not answered_said:
        said += answered_sentences(bundle, arm)
    if said:
        lines.notes.append(f"{f'On {name}: ' if name else ''}{said.strip()}")


def _laid(lines: _Lines, readings: CampaignReadings, forms: PageForms) -> list[tuple[str, list[str]]]:
    """Every line of the lead in order, each with the decisions it says."""
    told = [reading for reading in lines.readings if reading.shows is not None]
    some_shown = any(reading.shows != "likely" for reading in told)
    rest = lines.unshown or len(told) < len(lines.readings)
    laid: list[tuple[str, list[str]]] = []
    if not (some_shown or lines.kept) and (lines.unshown or lines.readings):
        nothing = _nothing_shown(lines, readings)
        laid.append((f"{nothing}; see the table.", [nothing]))
    laid += _version_lines(told, choice=readings.kind == "choice")
    laid += lines.kept
    if rest and (some_shown or lines.kept):
        laid.append((NOTHING_ELSE, []))
    waits = _held_lines(lines.held)
    if lines.spent:
        waits[-1] += f" {ASK_AGAIN}"
    laid += [(line, []) for line in waits]
    laid += [(line, []) for line in lines.notes]
    ungraded, ran = lines.ungraded
    if ungraded:
        of = f"{forms.count(ungraded).text} of {forms.count(ran).text}"
        laid.append((f"Trials not graded, so in no rate here: {of}, listed under Trials.", []))
    laid += [(line, []) for line in next_steps(lines.steps, family_size=readings.family_size, forms=forms)]
    return laid


def _nothing_shown(lines: _Lines, readings: CampaignReadings) -> str:
    """What the lead opens on where no version is shown to be anything."""
    if readings.kind == "choice":
        return "No version is shown better than another"
    control = readings.control_label or "the control"
    versions = [label for key, label in readings.arm_labels().items() if key != readings.control]
    if len(versions) == 1:
        inside = ", nor within the margin you accept" if lines.margined else ""
        return f"{versions[0]} is shown neither better nor worse than {control}{inside}"
    inside = ", or within the margin you accept" if lines.margined else ""
    return f"No version is shown better or worse than {control}{inside}"


def _version_lines(told: Sequence[_ToldReading], *, choice: bool) -> list[tuple[str, list[str]]]:
    """A line for each version something is told of: the decision, then the figures it rests on. Those with something
    shown come before those with only a likely gap, and each keeps the campaign's order."""
    by_arm: dict[str, list[_ToldReading]] = {}
    for reading in told:
        by_arm.setdefault(reading.arm, []).append(reading)
    laid = []
    for held in sorted(by_arm.values(), key=lambda held: all(one.shows == "likely" for one in held)):
        # The strongest first; the sort keeps the aspects' order within each.
        held = sorted(held, key=lambda one: one.came_to[0:1])
        groups: dict[tuple[object, ...], list[_ToldReading]] = {}
        for one in held:
            groups.setdefault(one.came_to, []).append(one)
        clauses: list[str] = []
        for group in groups.values():
            aspects: dict[str, list[str]] = {}
            for one in group:
                aspects.setdefault(one.against, []).append(one.aspect)
            # Those it comes to the same against on the same aspects are said together.
            together: dict[tuple[str, ...], list[str]] = {}
            for against, on in aspects.items():
                together.setdefault(tuple(on), []).append(against)
            for where, those in together.items():
                # A change has one control, which the line names once.
                than = listed(those) if choice or not clauses else ""
                clauses.append(group[0].clause(than, _on(where)))
        joined = ("; " if any("," in clause for clause in clauses) else ", ").join(clauses)
        decision = f"{held[0].arm} {joined}"
        figures = _figures([one for group in groups.values() for one in group], choice=choice)
        unread = "".join(f" {one.unread}." for one in held if one.unread)
        laid.append((f"{decision}.{f' {figures}.' if figures else ''}{unread}", [decision]))
    return laid


def _figures(held: Sequence[_ToldReading], *, choice: bool) -> str:
    """What a line's decision rests on, reading by reading: ``Pass rate 40% → 100% on billing (luck 0.9%) · 40% → 0% on
    tone (luck 2%)``, the measure named where it changes."""
    said = []
    named = ""
    for one in held:
        if one.levels is None:
            continue
        measure = "" if one.measure == named else f"{one.measure} "
        named = one.measure
        against = f" against {one.against}" if choice else ""
        luck = f" (luck {one.luck})" if one.luck else ""
        added = f" {one.added}" if one.added else ""
        said.append(f"{measure}{one.levels[0]} → {one.levels[1]}{against}{_on([one.aspect])}{luck}{added}")
    return " · ".join(said)


def _held_lines(held: Mapping[tuple[str, str], Mapping[str, Sequence[str]]]) -> list[str]:
    """Which versions are not judged, on which aspects, and why: ``v3 not judged on tone (added after the first
    results).``, and ``No pair is judged on billing, since this is read 2 of a plan of 1.``"""
    said = []
    for (head, why), who in held.items():
        together: dict[tuple[str, ...], list[str]] = {}
        for arm, aspects in who.items():
            together.setdefault(tuple(aspects), []).append(arm)
        said += [f"{listed(arms)}{head}{_on(aspects)}{why}." for aspects, arms in together.items()]
    return said


def _on(aspects: Sequence[str]) -> str:
    """Where a clause holds, opening on its space; empty on a page of one aspect."""
    named = [aspect for aspect in aspects if aspect]
    return f" on {listed(named)}" if named else ""
