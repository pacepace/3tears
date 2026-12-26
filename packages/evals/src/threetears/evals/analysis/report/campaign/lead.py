"""A campaign page's first lines where it compares more than one reading: what is shown, a line for each version.

One version on one aspect is one sentence, which :mod:`.page` writes. Several in turn are a paragraph no reader can take
in, so here a version's readings are gathered into one line: what it is shown to be and on which aspects, in bold, then
each figure that rests on, the control's level first. A likely gap has its line too, said to be not shown, since a reader
told only that nothing else is shown would miss a version that is likely worse. One line says that nothing else is shown and
where to find it: the table under the lead has the pass rate alone, so any other reading an aspect leads on is in the
contrasts under that aspect. As a campaign may be decided on more than the reading an aspect leads on, what is shown or
likely on another, as on cost, is said beside a line that speaks for it: one that nothing, or nothing else, is shown, or an
aspect's own sentence, which speaks for all its readings and may name only some.

What every page must hold to is decided once, whatever an aspect leads on. Why a reading is not judged or not tested is asked
before what it shows (:func:`_not_judged`). An aspect's other readings are gathered at one place (:func:`_read_besides`), and
which of them are said is asked at one (:func:`_laid`). An aspect whose test setup failed says that alone (:func:`leads_on`).

How many comparisons a luck figure is read among is not said here: the line under the lead that explains luck says it,
once (:func:`~.provenance.luck_blocks`). A reading a quick comparison's bet calls keeps the sentences its print says, a
line each, its advice before them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Literal

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.bundle.trials import holds_a_check, pass_count
from threetears.evals.analysis.campaign_readings import AspectReading, CampaignReadings, PairReading
from threetears.evals.analysis.completeness import bundle_has_no_verdict, setup_failed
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
    arms_withheld,
    aspect_shows,
    marked_lead,
    next_steps,
    pair_levels,
    pair_luck,
    read_past_plan,
    row_levels,
    row_luck,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import ChangeLuck, pass_rate_withheld
from threetears.evals.analysis.report.luck_words import (
    LEAD,
    NO_WORSE,
    WITHIN_MARGIN,
    Withheld,
    accepted_words,
    luck_way,
    not_judged,
)
from threetears.evals.analysis.report.model import DisclosureBlock, Report, ReportBlock, Verdict
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.verdict import (
    MIN_CASES,
    VerdictLine,
    advised_verdicts,
    answered_nothing,
    answered_sentences,
    arms_tie_on_pass_rate,
    besides_verdicts,
    graded_contrast,
    is_cost,
    is_pass_rate,
    led_sentences,
    led_verdicts,
    under_the_floor,
    ungraded_sentences,
)
from threetears.evals.analysis.style import EVIDENCE_TERM, LUCK_TERM, UNDECIDED_TERM, as_sentence
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import Aspect

__all__ = ["aspect_line", "compares_several", "leads_on", "linked_term", "not_graded", "version_lead"]

#: What a line may say a reading comes to (:attr:`_ToldReading.shows`).
type _Shows = Literal["shown", "inside", "likely"]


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
    :ivar measure: The reading's name; of one no aspect leads on that is a cost, ``cost``.
    :ivar tabled: Whether the scorecard's table holds it, which has the pass rate alone.
    :ivar levels: The figure it moved from, and to.
    :ivar luck: Its luck, where the line gives it; else None.
    :ivar added: What its table's words add to the decision, opening on its own space or stop; empty for nothing.
    :ivar unread: Why trials nobody read keep it from being said more strongly; empty where they do not.
    :ivar left_out: Whether its aspect's own sentence, which speaks for every reading there, does not name it.
    """

    arm: str
    against: str
    aspect: str
    shows: _Shows | None
    better: bool = True
    margin: str = ""
    in_points: bool = True
    lead: bool = False
    measure: str = ""
    tabled: bool = True
    levels: tuple[str, str] | None = None
    luck: ChangeLuck | None = None
    added: str = ""
    unread: str = ""
    left_out: bool = False

    @property
    def came_to(self) -> tuple[object, ...]:
        """What it shares with every other reading one clause can say it with, the strongest first."""
        rank = ("shown", "inside", "likely").index(self.shows) if self.shows is not None else 3
        # Only a clause about a margin says its size.
        size = (self.margin, self.in_points) if self.shows == "inside" else None
        return rank, self.shows, self.better, size, self.lead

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
            against = f" against {than}" if than else ""
            said = f"{NO_WORSE}{against}{on}" if self.better else f"shown worse{beyond}, {WITHIN_MARGIN}"
        else:
            shown, _, after = luck_way(
                "shown" if self.shows == "shown" else "likely", "better" if self.better else "worse"
            ).partition(",")
            said = f"{shown}{beyond}{f',{after}' if after else ''}"
        return f"{said}, {LEAD}" if self.lead else said


@dataclass
class _Lines:
    """What the lines are built from, aspect by aspect.

    :ivar advice: What to do on each aspect whose sentences are not kept, which opens the lead.
    :ivar readings: Every reading a line may gather.
    :ivar besides: What is shown, or likely, on a reading no aspect leads on, by its name.
    :ivar constant: The change on such a reading that was the same on every case, so that no test can set it against luck:
        its table's words, with each aspect they are said of and whether its own sentence leaves them out.
    :ivar tied: Whether the versions of some aspect tie on its pass rate, so that nothing on it can be shown. That they
        did alike is no finding, so no line says it.
    :ivar margined: Whether any reading is held to a margin the campaign accepts.
    :ivar kept: The lines said whole, each with its decisions.
    :ivar kept_shows: Whether one of them says that something is shown.
    :ivar held: Why some are not judged or not tested, each reason with the versions it is said of by aspect, and whether
        it is a plan with no read left.
    :ivar notes: What is said of trials not read, after everything else.
    :ivar ungraded: The trials nothing graded, and all that ran, over every aspect.
    :ivar steps: The likely rows, whose cases to settle them are said.
    :ivar undecided: Whether a line said whole leaves two versions undecided.
    :ivar graded: Whether one grades the evidence of such a reading instead.
    :ivar by_luck: Whether one says a decision by its luck.
    """

    advice: list[str] = field(default_factory=list)
    readings: list[_ToldReading] = field(default_factory=list)
    besides: dict[str, list[_ToldReading]] = field(default_factory=dict)
    constant: dict[tuple[str, str], list[tuple[str, bool]]] = field(default_factory=dict)
    tied: bool = False
    margined: bool = False
    kept: list[tuple[str, list[str]]] = field(default_factory=list)
    kept_shows: bool = False
    held: dict[tuple[str, str, bool], dict[str, list[str]]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    ungraded: tuple[int, int] = (0, 0)
    steps: list[tuple[AspectReading, ChangeLuck | None, AnalysisContextBundle, str]] = field(default_factory=list)
    undecided: bool = False
    graded: bool = False
    by_luck: bool = False

    def hold(self, who: str, aspect: str, held: Withheld, past_plan: tuple[int, int] | None) -> None:
        """Say that nothing is claimed of a reading, and why; past its plan, which read this is."""
        why = f" ({held.why})" if past_plan is None else f": this is read {past_plan[0]} of a plan of {past_plan[1]}"
        self.held.setdefault((f" {held.head}", why, past_plan is not None), {}).setdefault(who, []).append(aspect)

    def hold_untested(self, who: str, aspect: str, why: str | None) -> None:
        """Say that a reading was not tested, and why: whatever its figures came to, it shows nothing."""
        self.held.setdefault((" not tested", f" ({why})" if why else "", False), {}).setdefault(who, []).append(aspect)

    def hold_pairs(self, aspect: str, past_plan: tuple[int, int]) -> None:
        """Say once that no two versions of an aspect are judged, its plan being spent."""
        why = f", since this is read {past_plan[0]} of a plan of {past_plan[1]}"
        self.held.setdefault(("", why, True), {}).setdefault("No pair is judged", []).append(aspect)


def compares_several(readings: CampaignReadings, reports: Mapping[str, Report]) -> bool:
    """Whether the page compares versions on more than one reading, so that its lead is lines and not a sentence.

    :param readings: What code read off the campaign.
    :param reports: Each aspect's own page, by its label.
    :return: Whether it does.
    """
    # Counted where they ran: versions compared on numbers alone have no row on the pass rate.
    versions = {board.variant_key for report in reports.values() for board in report.bundle.scoreboard}
    return readings.kind != "measurement" and (len(reports) > 1 or len(versions) > 2)


def leads_on(
    aspect: Aspect, readings: CampaignReadings, report: Report
) -> Literal["setup failed", "contrasts", "own line", "tie", "rows", "pairs", "neither"]:
    """What the page's lead says of an aspect, whichever form it takes: the one sentence of a page of one version on one
    aspect, and a line for each version. Each form words what this chooses, and neither chooses again.

    A reading that every version ties on is never what a page leads on, so an aspect's contrasts are those on the first of
    its graders' measures that tells its versions apart (:func:`~threetears.evals.analysis.report.verdict.led_verdicts`),
    and the pass rate leads only where it does (:func:`~threetears.evals.analysis.report.verdict.arms_tie_on_pass_rate`).

    :param aspect: The aspect.
    :param readings: What code read off the campaign.
    :param report: The aspect's own page, which has a verdict.
    :return: ``setup failed``, its own verdict line alone, where it would lead on its graders' readings and its test setup
        lost too many trials for any to be a verdict (a row of the scorecard counts its version's lost trials itself);
        ``contrasts``, on the first of its graders' measures that tells its versions apart; ``own line``, its own
        verdict line, where nothing it grades can fail a trial and it has no rate; ``tie``, that its versions tie on the
        pass rate; ``rows``, its versions' pass rates against the control's; ``pairs``, its pairs; else ``neither``.
    """
    order = aspect.design.measure_order if aspect.design is not None else []
    rows = bool(readings.on_aspect(aspect.label))
    pairs = any(pair.aspect == aspect.label for pair in readings.pairs)
    led = bool(led_verdicts(report.bundle, report.verdicts, order))
    if led or not (holds_a_check(report.bundle) or rows or pairs):
        return "setup failed" if setup_failed(report.bundle) else "contrasts" if led else "own line"
    if arms_tie_on_pass_rate(report.bundle):
        return "tie"
    return "rows" if rows else "pairs" if pairs else "neither"


def not_graded(readings: CampaignReadings, bundle: AnalysisContextBundle, label: str, *, counted: bool = True) -> str:
    """What the page's lead says of the trials nothing graded on an aspect
    (:func:`~threetears.evals.analysis.report.verdict.ungraded_sentences`), each version by the campaign's label.

    :param readings: What code read off the campaign.
    :param bundle: The aspect's evidence.
    :param label: The aspect's label.
    :param counted: Whether to count them, for a lead that does not count them for the whole page.
    :return: The sentences; empty where there is nothing to say.
    """
    labels = readings.arm_labels()
    ahead = [
        (pair.ahead, pair.second if pair.ahead == pair.first else pair.first)
        for pair in readings.pairs
        if pair.aspect == label and pair.ahead is not None
    ]
    said = ungraded_sentences(
        bundle, lambda key: labels.get(key, key), case_namer(bundle), ahead=ahead, counted=counted
    )
    return said.strip()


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


def linked_term(*, by_luck: bool, undecided: bool, graded: bool) -> str | None:
    """The glossary's term a lead links at its first use: the word its decisions turn on, whichever form it takes.

    :param by_luck: Whether a decision is said by how often luck alone would do it.
    :param undecided: Whether one leaves two versions undecided.
    :param graded: Whether one grades the evidence of a reading a bet left open.
    :return: The term; None where no decision turns on one.
    """
    return LUCK_TERM if by_luck else UNDECIDED_TERM if undecided else EVIDENCE_TERM if graded else None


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
    """The page's lead where it compares more than one reading (:func:`compares_several`), on what each aspect leads on
    (:func:`leads_on`).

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
        if leads_on(aspect, readings, report) == "setup failed":
            _keep_line(lines, aspect_line(aspect, readings, report, aspect_forms), name=name)
            continue
        answered_said = _read_aspect(
            lines, aspect, readings, report, name=name, asked=asked, forms=forms, aspect_forms=aspect_forms
        )
        _note_unread(lines, readings, report.bundle, aspect.label, name=name, answered_said=answered_said)

    laid = _laid(lines, readings, forms)
    if not laid:
        return []
    text = "\n".join(" ".join(line.split()) for line, _ in laid)
    decisions = [" ".join(decision.split()) for _, said in laid for decision in said]
    by_luck = lines.by_luck or any(one.luck is not None for one in lines.readings if one.shows is not None)
    term = linked_term(by_luck=by_luck, undecided=lines.undecided, graded=lines.graded)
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
    """Put what the page leads on for one aspect into the lines, what to do first.

    :return: Whether it said how many trials each arm answered, where nothing graded can fail one.
    """
    bundle, own = report.bundle, aspect_forms.get(aspect.label)
    order = aspect.design.measure_order if aspect.design is not None else []
    on = f" on {name}" if name else ""
    leads = leads_on(aspect, readings, report)
    # Read off the reading fixed in advance, whatever the lead passes over as tied.
    fixed = advised_verdicts(bundle, report.verdicts, order)
    advised = contrast_advice(bundle, forms=own, on=on)(fixed) if fixed else None
    led = led_verdicts(bundle, report.verdicts, order) if leads == "contrasts" else []
    # Whether the scorecard's table has a row for it.
    rated = bool(readings.on_aspect(aspect.label))
    by_bet = any(graded_contrast(bundle, verdict) for verdict in led)
    if advised is not None and not by_bet:
        lines.advice.append(advised.said)
    # The contrasts the lines say of it; and where that is its own verdict line, the line.
    said: Sequence[Verdict] = led
    kept: VerdictLine | None = None
    answered_said = False
    if by_bet:
        # What to do opens the aspect's own sentences, as it opens its page and the print.
        opens = "" if advised is None else f"{advised.said} "
        _keep_graded(lines, led, bundle, report, order, opens=opens, own=own, on=on, asked=asked)
    elif leads == "contrasts":
        standing = contrast_standing(bundle, forms=own)
        for verdict in led:
            tabled = rated and is_pass_rate(bundle, verdict)
            stands = standing(verdict)
            _read_verdict(lines, verdict, stands, bundle, readings.control, name=name, asked=asked, tabled=tabled)
    elif leads == "own line":
        line = aspect_line(aspect, readings, report, aspect_forms)
        kept = _keep_own(lines, line, bundle, name=name, control=readings.control)
        answered_said = True
    elif leads == "neither":
        shows = aspect_shows(readings, aspect.label, bundle=bundle)
        decision = f"On {name}, {shows}" if name else as_sentence(shows)
        lines.kept.append((f"{decision}.", [decision]))
    else:
        rows = readings.on_aspect(aspect.label)
        pairs = [pair for pair in readings.pairs if pair.aspect == aspect.label]
        if pairs and (past_plan := read_past_plan(bundle)) is not None:
            lines.hold_pairs(name, past_plan)
        elif leads == "tie":
            own_line = None if readings.kind == "choice" else aspect_line(aspect, readings, report, aspect_forms)
            kept = _read_tie(lines, aspect, rows, pairs, own_line, readings, report, name=name)
        elif leads == "rows":
            told = [_read_row(lines, row, readings, bundle, name=name, asked=asked, forms=forms) for row in rows]
            # A share the lines do not print is said beside them, as every other count of the answered is.
            answered_said = rate_words([bundle]) is ANSWERED_WORDS and all(told)
        else:
            for pair in pairs:
                _read_pair(lines, pair, readings, bundle, name=name, forms=forms)
    _read_besides(lines, bundle, report, said, kept, name=name, asked=asked, own=own, rated=rated)
    return answered_said


def _keep_graded(
    lines: _Lines,
    led: Sequence[Verdict],
    bundle: AnalysisContextBundle,
    report: Report,
    order: Sequence[str],
    *,
    opens: str,
    own: PageForms | None,
    on: str,
    asked: bool,
) -> None:
    """Keep the sentences a quick comparison's print says of the contrasts its bet read, a line each, the first after
    ``opens``."""
    led_as = partial(
        led_sentences, bundle, report.verdicts, order, asked=asked, on=on, words=contrast_lead(bundle, forms=own)
    )
    decided = [decision.removesuffix(".") for decision in led_as()]
    said = led_as(evidence=contrast_evidence(bundle, forms=own))
    said[0] = f"{opens}{said[0]}"
    lines.kept += [(line, [decision]) for line, decision in zip(said, decided, strict=True)]
    graded = [graded_contrast(bundle, verdict) for verdict in led]
    waits = [by_bet for verdict, by_bet in zip(led, graded, strict=True) if verdict.outcome == "not_separated"]
    lines.graded = lines.graded or any(waits)
    lines.undecided = lines.undecided or not all(waits)
    lines.by_luck = lines.by_luck or any(
        verdict.luck is not None and not by_bet for verdict, by_bet in zip(led, graded, strict=True)
    )
    lines.kept_shows = lines.kept_shows or _says_shown(led)


def _keep_line(lines: _Lines, line: VerdictLine, *, name: str) -> None:
    """Keep an aspect's own verdict line whole, as its page and the quick print say it."""
    decisions = [as_sentence(one) if index == 0 else one for index, one in enumerate(line.decisions)]
    lines.kept.append((f"{f'On {name}: ' if name else ''}{as_sentence(line.lead)}", decisions))
    lines.undecided = lines.undecided or line.undecided
    lines.graded = lines.graded or line.graded
    lines.by_luck = lines.by_luck or line.by_luck
    # A line decides more than what is shown: that a version is not compared, or that its question is untested.
    lines.kept_shows = lines.kept_shows or _says_shown(line.states)


def _says_shown(verdicts: Sequence[Verdict]) -> bool:
    """Whether any contrast a line states is shown to be something."""
    return any(verdict.reason in ("separated", "inside_margin") for verdict in verdicts)


def _keep_own(
    lines: _Lines, line: VerdictLine, bundle: AnalysisContextBundle, *, name: str, control: str | None
) -> VerdictLine | None:
    """Keep the own line of an aspect that has no pass rate, with why any version on it is not judged, which the line does
    not say; where none is judged that is all there is to say.

    :return: The line, where it is kept.
    """
    held = [
        control is not None and _not_judged(lines, arm, name, bundle, None, whole=arms_withheld(bundle, control, key))
        for key, arm in line.compares
    ]
    if held and all(held) and line.undecided:
        return None
    _keep_line(lines, line, name=name)
    return line


def _not_judged(
    lines: _Lines,
    who: str,
    name: str,
    bundle: AnalysisContextBundle,
    withheld: str | None,
    *,
    whole: str | None = None,
    untested: bool = False,
    why: str | None = None,
) -> bool:
    """Whether a reading is not judged, or was not tested, which the lines then say, with why. A version that came late, or
    whose run is still going, is held back however many cases it has, so that is said before that they are too few; a change
    alike on every one of too few is only that they are.

    :param who: The version, or the pair.
    :param name: What the page calls the aspect.
    :param withheld: Why the reading itself is not judged; None where it is.
    :param whole: Why nothing on the aspect is (:func:`arms_withheld`), where the reading may not be what it is decided on.
    :param untested: Whether no test read it.
    :param why: Why none did.
    """
    alike = untested and withheld == "constant"
    for reason in (None if alike else withheld, whole):
        if (held := not_judged(reason)) is not None:
            # prose-canary: allow — why a luck figure is withheld is a token code decides, never prose
            lines.hold(who, name, held, read_past_plan(bundle) if reason == "spent" else None)
            return True
    if untested:
        lines.hold_untested(who, name, why)
    return untested


def _read_tie(
    lines: _Lines,
    aspect: Aspect,
    rows: Sequence[AspectReading],
    pairs: Sequence[PairReading],
    line: VerdictLine | None,
    readings: CampaignReadings,
    report: Report,
    *,
    name: str,
) -> VerdictLine | None:
    """Put an aspect whose versions tie on the pass rate into the lines: a tie is open, and one that is not judged is no tie.

    :param line: The aspect's own line; None where the campaign names no control.
    :return: The line, where it is kept.
    """
    bundle, control = report.bundle, readings.control
    held = [
        *(
            control is not None
            and _not_judged(lines, row.arm_label, name, bundle, None, whole=arms_withheld(bundle, control, row.arm))
            for row in rows
        ),
        *(
            _not_judged(lines, _paired(pair), name, bundle, None, whole=arms_withheld(bundle, pair.first, pair.second))
            for pair in pairs
        ),
    ]
    if held and all(held):
        return None
    if (name or any(held)) and (line is None or line.undecided):
        lines.tied = True
    elif line is None:
        decision = as_sentence(aspect_shows(readings, aspect.label, bundle=bundle))
        lines.kept.append((f"{decision}.", [decision]))
        lines.undecided = True
    else:
        _keep_line(lines, line, name=name)
        return line
    return None


def _untested_contrast(verdict: Verdict) -> bool:
    """Whether no test read a contrast, whatever its typed outcome, which too few cases may still set."""
    return verdict.past_plan is None and verdict.reason in ("too_few_cases", "untestable")


def _contrast_shows(
    bundle: AnalysisContextBundle, verdict: Verdict, luck: ChangeLuck | None
) -> tuple[_Shows | None, bool]:
    """What a contrast that is judged comes to, and which way it runs."""
    if verdict.outcome == "equivalent":
        return "inside", not verdict.shown_worse
    if verdict.outcome in ("improved", "regressed"):
        return "shown", verdict.outcome == "improved"
    # Evidence a bet read is graded by its strength, and never called likely.
    if luck is not None and _likely(luck) and not graded_contrast(bundle, verdict):
        return "likely", bool(luck.better)
    return None, False


def _read_besides(
    lines: _Lines,
    bundle: AnalysisContextBundle,
    report: Report,
    said: Sequence[Verdict],
    kept: VerdictLine | None,
    *,
    name: str,
    asked: bool,
    own: PageForms | None,
    rated: bool,
) -> None:
    """Put what an aspect shows on any reading its lines do not say into them: what is shown, what is only likely, and what
    changed alike on every case, which no test can set against luck. A reader told of none would take them for nothing.

    :param said: The contrasts the lines say.
    :param kept: The aspect's own verdict line, where that is what they say. Among several aspects, one that says something
        is shown leaves the readings it does not name open, a cost aside, which no page leads on; alone on its page, it says
        what its print does and no more.
    :param rated: Whether the scorecard's table has a row for the aspect.
    """
    standing = contrast_standing(bundle, forms=own)
    names_some = bool(name) and kept is not None and _says_shown(kept.states)
    for verdict in besides_verdicts(bundle, report.verdicts, said if kept is None else kept.states):
        stands = standing(verdict)
        if _untested_contrast(verdict):
            continue
        if verdict.past_plan is None and stands.withheld == "constant":
            lines.constant.setdefault((verdict.heading, verdict.words), []).append((name, kept is not None))
        if verdict.past_plan is not None or not_judged(stands.withheld) is not None:
            continue
        shows, better = _contrast_shows(bundle, verdict, stands.luck)
        told = _ToldReading(
            arm=verdict.arm,
            against=verdict.control or "",
            aspect=name,
            shows=shows,
            better=better,
            lead=asked and verdict.aspect is None,
            measure="cost" if is_cost(verdict.name, bundle) else verdict.heading,
            tabled=rated and is_pass_rate(bundle, verdict),
            left_out=kept is not None,
        )
        if shows is not None:
            lines.besides.setdefault(verdict.heading, []).append(told)
        elif names_some and not is_cost(verdict.name, bundle):
            lines.readings.append(told)


def _read_verdict(
    lines: _Lines,
    verdict: Verdict,
    standing: ContrastStanding,
    bundle: AnalysisContextBundle,
    control: str | None,
    *,
    name: str,
    asked: bool,
    tabled: bool,
) -> None:
    """Put a grader's reading an aspect leads on into the lines."""
    withheld = "spent" if verdict.past_plan is not None else standing.withheld
    untested, why, key = _untested_contrast(verdict), verdict.reason_detail, verdict.variant_key
    # One no test read has no luck to say why it is withheld, so what holds the version back is asked of the aspect.
    whole = arms_withheld(bundle, control, key) if untested and control is not None and key is not None else None
    if _not_judged(lines, verdict.arm, name, bundle, withheld, whole=whole, untested=untested, why=why):
        return
    shows, better = _contrast_shows(bundle, verdict, standing.luck)
    # A margin its measure or its runs declare is none the reader accepted.
    lines.margined = lines.margined or verdict.margin_source == "campaign"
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
            tabled=tabled,
            levels=standing.levels,
            added=standing.added,
        ),
        standing.luck,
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
) -> bool:
    """Put a version's pass rate on an aspect into the lines.

    :return: Whether its line gives the rate.
    """
    control, why = readings.control, _untested(row, readings, bundle)
    withheld = None if control is None else pass_rate_withheld(bundle, control, row.arm)
    # Its rate may be a lead, and what the aspect is decided on not judged.
    whole = None if control is None else arms_withheld(bundle, control, row.arm)
    if _not_judged(
        lines,
        row.arm_label,
        name,
        bundle,
        withheld,
        whole=whole if why is not None else None,
        untested=why is not None,
        why=why,
    ):
        return False
    luck = row_luck(row, bundle, control)
    likely = row.reading == "unclear" and _likely(luck)
    inside = row.reading == "within_margin" or (row.reading == "worse" and row.within_margin)
    shows: _Shows | None = (
        "inside" if inside else "likely" if likely else "shown" if row.reading in ("better", "worse") else None
    )
    if shows is None and _not_judged(lines, row.arm_label, name, bundle, None, whole=whole):
        return False
    lines.margined = lines.margined or row.margin is not None
    if likely and row.margin is None:
        # One held to a margin is settled by the margin's test, and the To settle table has the cases that takes.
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
    return shows is not None


def _untested(row: AspectReading, readings: CampaignReadings, bundle: AnalysisContextBundle) -> str | None:
    """Why a version's pass rate is not tested against the control's; None where it is."""
    silent = answered_nothing(bundle)
    if row.arm in silent:
        return "no answer was graded"
    if readings.control in silent:
        return f"no answer of {readings.control_label}'s was graded"
    cases = min(row.control_cases, row.arm_cases)
    return under_the_floor(cases) if cases < MIN_CASES else None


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
    # One that answered nothing passed no trial, as the pairs' own tables count it.
    cases = min(pair.first_cases, pair.second_cases)
    withheld = arms_withheld(bundle, pair.first, pair.second)
    few = cases < MIN_CASES
    if _not_judged(lines, _paired(pair), name, bundle, withheld, untested=few, why=under_the_floor(cases)):
        return
    luck = pair_luck(pair, readings, bundle)
    likely = pair.ahead is None and _likely(luck)
    first = pair.ahead == pair.first if pair.ahead is not None else pair.change >= 0
    shows: Literal["shown", "likely"] | None = "shown" if pair.ahead is not None else "likely" if likely else None
    levels, both = pair_levels(pair, bundle, forms) if shows is not None else (None, None)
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
            added="" if both is None else f", over the {forms.count(both).text} cases both ran",
        ),
        luck,
    )


def _paired(pair: PairReading) -> str:
    """How a line names a pair it claims nothing of."""
    return f"{pair.first_label} against {pair.second_label}"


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
    said = luck.unknown_said(reading.arm, reading.against)
    unread = f"{f'On {reading.aspect}: ' if reading.aspect else ''}{said}." if said else ""
    if unread and reading.shows is None:
        lines.notes.append(unread)
    lines.readings.append(
        replace(
            reading,
            luck=None if luck.silent or by_margin else luck,
            unread="" if reading.shows is None else unread,
        )
    )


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
    said = not_graded(readings, bundle, label, counted=False)
    counts = [pass_count(bundle, board) for board in bundle.scoreboard]
    ungraded, ran = lines.ungraded
    lines.ungraded = (ungraded + sum(one.ungraded for one in counts), ran + sum(one.ran for one in counts))
    if not answered_said:
        said += answered_sentences(bundle, lambda key: labels.get(key, key))
    if said:
        lines.notes.append(f"{f'On {name}: ' if name else ''}{said.strip()}")


def _laid(lines: _Lines, readings: CampaignReadings, forms: PageForms) -> list[tuple[str, list[str]]]:
    """Every line of the lead in order, each with the decisions it says."""
    told = [reading for reading in lines.readings if reading.shows is not None]
    some_shown = lines.kept_shows or any(reading.shows != "likely" for reading in told)
    laid: list[tuple[str, list[str]]] = [(said, []) for said in lines.advice]
    open_ones = lines.tied or len(told) < len(lines.readings)
    if none_shown := not some_shown and bool(lines.tied or lines.readings):
        nothing = _nothing_shown(lines, readings)
        laid.append((f"{nothing}; see {_where_open(lines)}.", [nothing]))
    laid += _version_lines(told, choice=readings.kind == "choice")
    laid += lines.kept
    # Either line speaks for every reading, so it would be false beside one that is shown, and hide one that is likely. Else
    # only an aspect's own sentence does, for those of its aspect.
    every = none_shown or open_ones
    besides = {heading: [one for one in held if every or one.left_out] for heading, held in lines.besides.items()}
    constant = {said: [on for on, left_out in held if every or left_out] for said, held in lines.constant.items()}
    laid += [(line, []) for line in [*_beside_lines(besides), *_constant_lines(constant)]]
    if some_shown and open_ones:
        laid.append((f"Nothing else is shown; see {_where_open(lines)}.", []))
    laid += [(line, []) for line in _held_lines(lines.held)]
    laid += [(line, []) for line in lines.notes]
    ungraded, ran = lines.ungraded
    if ungraded:
        of = f"{forms.count(ungraded).text} of {forms.count(ran).text}"
        laid.append((f"Trials not graded, so in no rate here: {of}, listed under Trials.", []))
    laid += [(line, []) for line in next_steps(lines.steps, family_size=readings.family_size, forms=forms)]
    return laid


def _where_open(lines: _Lines) -> str:
    """Where a reader finds what the lines leave open: the scorecard's table, or the contrasts of each aspect that leads on a
    reading the table does not hold."""
    left = [one for one in lines.readings if one.shows is None]
    if not left and not lines.tied:
        # Every one is likely, and has its line.
        left = lines.readings
    under = list(dict.fromkeys(one.aspect for one in left if not one.tabled))
    contrasts = f"Contrasts{f' under {listed(under)}' if any(under) else ''}"
    if not under:
        return "the table"
    return f"the table and {contrasts}" if lines.tied or any(one.tabled for one in left) else contrasts


def _nothing_shown(lines: _Lines, readings: CampaignReadings) -> str:
    """What the lead opens on where no version is shown to be anything on what its aspects lead on, which is not named (one
    every version ties on may be among them): where another reading shows what this denies, that one is excepted."""
    if readings.kind == "choice":
        return "No version is shown better than another"
    control = readings.control_label or "the control"
    rated = (label for key, label in readings.arm_labels().items() if key != readings.control)
    # One compared on numbers alone has no row on the pass rate, and is named by what was read of it.
    versions = list(dict.fromkeys([*rated, *(one.arm for one in lines.readings)]))
    besides = dict.fromkeys(
        one.measure
        for told in lines.besides.values()
        for one in told
        # One only shown to be no worse than its margin is denied where the margin is.
        if one.shows == "shown" or (one.shows == "inside" and (lines.margined or not one.better))
    )
    but = f" on any reading but {listed(list(besides))}" if besides else ""
    if len(versions) == 1:
        inside = ", nor within the margin you accept" if lines.margined else ""
        said = f"{versions[0]} is shown neither better nor worse than {control}{inside}"
    else:
        inside = ", or within the margin you accept" if lines.margined else ""
        said = f"No version is shown better or worse than {control}{inside}"
    return f"{said}{',' if inside and but else ''}{but}"


def _beside_lines(besides: Mapping[str, Sequence[_ToldReading]]) -> list[str]:
    """What is shown, or likely, on the readings no aspect leads on, their figures left to the aspects' own tables:
    ``Production cost: v2 and v3 shown worse than production on billing.`` Those that show the same are said together."""
    alike: dict[str, list[str]] = {}
    for heading, told in besides.items():
        if not told:
            continue
        by_clause: dict[str, list[str]] = {}
        for arm, held in _by_arm(told):
            by_clause.setdefault(_clauses(held, choice=False), []).append(arm)
        said = "; ".join(f"{listed(arms)} {clause}" for clause, arms in by_clause.items())
        alike.setdefault(said, []).append(heading)
    return [f"{listed(headings)}: {said}." for said, headings in alike.items()]


def _constant_lines(constant: Mapping[tuple[str, str], Sequence[str]]) -> list[str]:
    """What changed by the same amount on every case, in its table's words: ``Production cost on billing: v2 costs 2.0× as
    much as production, not judged (every case changed by the same amount).``"""
    together: dict[str, list[str]] = {}
    for (heading, words), aspects in constant.items():
        if not aspects:
            continue
        together.setdefault(f"{heading}{_on(aspects)}", []).append(words)
    return [f"{where}: {'; '.join(said)}." for where, said in together.items()]


def _by_arm(told: Sequence[_ToldReading]) -> list[tuple[str, list[_ToldReading]]]:
    """Each version with its readings, in the campaign's order, the strongest of them first."""
    by_arm: dict[str, list[_ToldReading]] = {}
    for reading in told:
        by_arm.setdefault(reading.arm, []).append(reading)
    # The sort keeps the aspects' order within each.
    return [(arm, sorted(held, key=lambda one: one.came_to[0:1])) for arm, held in by_arm.items()]


def _alike(held: Sequence[_ToldReading]) -> list[list[_ToldReading]]:
    """A version's readings, those one clause can say together."""
    groups: dict[tuple[object, ...], list[_ToldReading]] = {}
    for one in held:
        groups.setdefault(one.came_to, []).append(one)
    return list(groups.values())


def _clauses(held: Sequence[_ToldReading], *, choice: bool) -> str:
    """What a version comes to, a clause for each thing it does and the aspects it does it on."""
    clauses: list[str] = []
    for group in _alike(held):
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
    return ("; " if any("," in clause for clause in clauses) else ", ").join(clauses)


def _version_lines(told: Sequence[_ToldReading], *, choice: bool) -> list[tuple[str, list[str]]]:
    """A line for each version something is told of: the decision, then the figures it rests on. Those with something
    shown come before those with only a likely gap, and each keeps the campaign's order."""
    laid = []
    for arm, held in sorted(_by_arm(told), key=lambda entry: all(one.shows == "likely" for one in entry[1])):
        decision = f"{arm} {_clauses(held, choice=choice)}"
        figures = _figures([one for group in _alike(held) for one in group], choice=choice)
        unread = "".join(f" {one.unread}" for one in held if one.unread)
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
        moved = f"{measure}{one.levels[0]} → {one.levels[1]}{against}{_on([one.aspect])}"
        said.append(f"{moved if one.luck is None else one.luck.beside(moved)}{one.added}")
    return " · ".join(said)


def _held_lines(held: Mapping[tuple[str, str, bool], Mapping[str, Sequence[str]]]) -> list[str]:
    """Which versions are not judged, on which aspects, and why: ``v3 not judged on tone (added after the first
    results).``, and ``No pair is judged on billing, since this is read 2 of a plan of 1.`` Those whose plan is spent come
    last, and what to do about it after them."""
    said = []
    for (head, why, _), who in sorted(held.items(), key=lambda entry: entry[0][2]):
        together: dict[tuple[str, ...], list[str]] = {}
        for arm, aspects in who.items():
            together.setdefault(tuple(aspects), []).append(arm)
        said += [f"{listed(arms)}{head}{_on(aspects)}{why}." for aspects, arms in together.items()]
    if any(spent for _, _, spent in held):
        said[-1] += f" {ASK_AGAIN}"
    return said


def _on(aspects: Sequence[str]) -> str:
    """Where a clause holds, opening on its space; empty on a page of one aspect."""
    named = [aspect for aspect in aspects if aspect]
    return f" on {listed(named)}" if named else ""
