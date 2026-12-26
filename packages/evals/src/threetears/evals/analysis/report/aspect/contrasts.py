"""The contrasts against the control: each decided (:func:`contrast_verdicts`), its evidence as the verdict line
states it (:func:`contrast_evidence`), the aspect's verdict over them and the guardrails (:func:`aspect_verdict`), and
the contrasts table and its rows (:func:`contrast_rows`).
"""

from __future__ import annotations

import functools
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, NamedTuple

from threetears.evals.analysis.bundle.schema import (
    ComparisonVerdict,
    AnalysisContextBundle,
    ComparedCell,
    ComparisonFamily,
    FamilyComparison,
    JudgedArm,
)
from threetears.evals.analysis.bundle.comparisons import (
    question_margin,
    read_by_bet,
    reading_range,
    tested_together,
)
from threetears.evals.analysis.bundle.surface import bundle_decision_surface
from threetears.evals.analysis.cells import cell_ref, unread_arms
from threetears.evals.analysis.comparison_luck import decided_family
from threetears.evals.analysis.completeness import bundle_stopped_short
from threetears.evals.analysis.depth import case_spread
from threetears.evals.analysis.errors import UnresolvableReference
from threetears.evals.analysis.quantities import PERCENT, delta_unit
from threetears.evals.analysis.references import resolve_reading
from threetears.evals.analysis.report.aspect.common import (
    BRACKET_NOTE,
    _arm_names,
    _at,
    case_namer,
    _cell_namer,
    _ChartLedger,
    _claim_arms,
    _control_key,
    _interval,
    _interval_on_delta,
    _level_text,
    _listed,
    _namer,
    _note,
    _placed_text,
    _unit_on,
)
from threetears.evals.analysis.report.aspect.guardrails import guardrail_verdicts
from threetears.evals.analysis.report.figures import ContrastPlaces, MeasureRuler, Rulers, bundle_rulers
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.report.keys.vocabulary import joint_guarantee, plan_condition
from threetears.evals.analysis.report.unit_once import interval_beside
from threetears.evals.analysis.report.model import (
    CellValue,
    DisclosureBlock,
    ReportBlock,
    TableBlock,
    TableCell,
    TableColumn,
    Verdict,
    VerdictReason,
)
from threetears.evals.analysis.report.number_forms.fixed import Printed
from threetears.evals.analysis.report.keys.luck import (
    ChangeLuck,
    adjusted_over,
    comparison_change,
    family_unkept,
    luck_withheld,
    moved_alike,
    ranges_read,
)
from threetears.evals.analysis.report.luck_words import (
    CALLED_INTERVAL,
    LEAD,
    SHOWN_WORSE_WITHIN,
    WITHIN_MARGIN,
    accepted_words,
    LUCK_HEADER,
    LUCK_UNKNOWN,
    LUCK_WITHHELD,
    SO_HEADER,
    inside_clause,
    likely_range_head,
    not_judged,
    range_levels,
    UNDECIDED,
    UNDECIDED_NO_LUCK,
)
from threetears.evals.analysis.report.parts.appendix_words import (
    CALLED_HEADER,
    CALLED_LEAD,
    CALLED_LEAD_DECIDED,
    CALLED_WORDS,
    listed,
)
from threetears.evals.analysis.report.parts.words import (
    CALLS_HELD,
    FAMILY_LEVEL_TEMPLATE,
    LEADS_HELD,
    NO_LUCK_FOR_ANY,
)
from threetears.evals.analysis.report.verdict import (
    MIN_CASES,
    Advised,
    VerdictLine,
    answered_nothing,
    arms_tie_on,
    breach_said,
    verdict_line,
)
from threetears.evals.analysis.report.words import (
    DECIDE_BY_PROOF_SENTENCE,
    ADVICE_CASES_DISAGREE,
    Accepted,
    LOWER_IS_BETTER,
    PROOF_PENDING,
    advice_fallen_words,
    advice_held_words,
    advice_lost_words,
    advice_margin_words,
    advice_words,
    advice_worst_words,
    cases_to_decide_sentence,
    comparison_words,
    decided_instead,
    decided_words,
    disclosure_at_each_look,
    disclosure_words,
    estimate_sentence,
    evidence_sentence,
    judged_heading,
    margin_test_words,
    proof_bar_words,
    primary_heading,
    reading_heading,
    reading_verb,
    reason_words,
    standing_side,
    standing_words,
    written_reason,
    SizedFor,
)
from threetears.evals.analysis.separation import POWER, NoSpread, PastAnyPlan, reading_cases_to_settle, rerun_read
from threetears.evals.analysis.stats import (
    ADVICE_BARS,
    DECLARED_DIRECTION_SHARE,
    EQUIVALENCE_NEEDS_RANGE,
    EVIDENCE_STEPS,
    INTERVAL_LEVEL,
    UNPAIRED_PROJECTION_CAP,
    bet_decided_at,
    interval_holds,
)
from threetears.evals.analysis.style import evidence_grade, unread_trials_said
from threetears.evals.kernel.claims.readings import claim_reading_is_share
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    METRIC_DESCRIPTORS,
    goal_check_measure,
    goal_check_of,
)
from threetears.evals.kernel.seeded_draw import SeededDraw
from threetears.evals.kernel.surface import DecisionSurface


def aspect_verdict(
    bundle: AnalysisContextBundle,
    *,
    measure_order: Sequence[str] = (),
    arm_labels: Mapping[str, str] | None = None,
    forms: PageForms | None = None,
) -> VerdictLine:
    """The verdict line an aspect's own page opens with, each arm by its variant's name, read without laying the page
    out: what a stored analysis of one aspect is listed by, and what the quick print's first line and the exit line
    print (:func:`~threetears.evals.analysis.report.verdict.verdict_line`).

    :param bundle: The aspect's evidence.
    :param measure_order: The aspect's graders' measures, in the order its design lists them.
    :param arm_labels: The names a surface prints the arms by, by variant key, which replace their variants' names
        (:func:`~threetears.evals.analysis.report.words.reader_arm_labels`, as a listing reads them); None names each
        arm by its variant.
    :param forms: The aspect page's forms, over its campaign's set of each measure
        (:meth:`~threetears.evals.analysis.report.forms.PageForms.of_aspects`), so the line reads every figure as the
        page does; None for an aspect that is its own campaign (its bundle's forms alone).
    :return: The verdict line.
    """
    # The line's verdicts and the figures they rest on are the aspect page's, decided once in the page's forms.
    if forms is None:
        forms = PageForms.of_bundle(bundle)
    return verdict_line(
        bundle,
        _namer(_arm_names(bundle, labels=arm_labels)),
        case_name=case_namer(bundle),
        verdicts=_typed_verdicts(bundle, forms, arm_labels=arm_labels),
        order=measure_order,
        evidence=contrast_evidence(bundle, forms=forms),
        advice=contrast_advice(bundle, forms=forms),
        words=contrast_lead(bundle, forms=forms),
    )


#: What a sentence calls the interval a change's luck is read by; the one a margin is read on; and the one a change is
#: called on where that is not the range its luck is read by.
_RANGE_SAID = "The likely range"
_INTERVAL_SAID = "The interval"
_CALLED_ON = CALLED_INTERVAL[0].lower() + CALLED_INTERVAL[1:]

#: What a drawn margin is read on, said once under a table that draws likely ranges on its other rows.
MARGIN_DRAWN = "Where a row draws a margin, its line is the interval the margin is read on, not its likely range."


def _tested(
    bundle: AnalysisContextBundle,
) -> dict[tuple[str, str, str, str | None], tuple[FamilyComparison, ComparisonFamily]]:
    """Each contrast the bundle tested with its family, by its arm, reading and aspect, as a verdict names it."""
    return {
        (comparison.contrast.variant_key, comparison.name, comparison.reading, family.aspect): (comparison, family)
        for family in bundle.multiple_comparisons.families
        for comparison in family.comparisons
    }


def contrast_lead(bundle: AnalysisContextBundle, *, forms: PageForms | None = None) -> Callable[[Verdict], str]:
    """What a page's first lines say each contrast verdict over ``bundle`` came to: its own words, with the margin's size
    where the margin is what it came to, since no column beside a sentence holds it: ``v2 shown worse than v1, within the
    25-point margin you accept``, ``v2 no more than 5 points worse than v1, the most you accept``.

    :param bundle: The aspect's evidence.
    :param forms: The aspect page's forms, built once for the page; None builds the bundle's own.
    :return: A contrast verdict's words.
    :raises ValueError: ``forms`` were built from another bundle.
    """
    page = forms if forms is not None else PageForms.of_bundle(bundle)
    if page.bundle is not bundle:
        raise ValueError("an aspect page's forms were handed in beside a bundle they were not built from")
    rulers, tested = bundle_rulers(bundle), _tested(bundle)

    def words(verdict: Verdict) -> str:
        found = tested.get((verdict.variant_key, verdict.name, verdict.reading, verdict.aspect))
        if found is None or verdict.outcome != "equivalent" or verdict.control is None:
            return verdict.words
        comparison, _ = found
        ruler = rulers.of(comparison.name, comparison.reading)
        if not (size := _accepted_size(bundle, verdict, comparison, ruler, page)):
            return verdict.words
        said = accepted_words(
            size, worse=verdict.shown_worse, points=ruler.unit == PERCENT, than=f" than {verdict.control}"
        )
        return f"{verdict.arm} {said}" + _added_words(comparison, None, verdict.heading, ruler, page, by_luck=False)

    return words


def contrast_evidence(
    bundle: AnalysisContextBundle, *, forms: PageForms | None = None
) -> Callable[[Verdict], str | None]:
    """The figures each contrast verdict over ``bundle`` rests on, as the sentences its verdict line says after the
    decision, each arm the subject: what each arm passed of its trials (or its mean, for a reading that is no rate),
    then what the interval allows the arm to be against the control, in points for a rate, over the cases the test
    read. Each figure is the contrasts table's, at its precision; the interval's level is the table's header's. A
    sentence carries at most three figures (:data:`~threetears.evals.analysis.style.MAX_NUMERALS`).

    :param bundle: The aspect's evidence.
    :param forms: The aspect page's forms (:meth:`~threetears.evals.analysis.report.forms.PageForms.of_bundle`), built
        once for the page; None for a verdict line read without its page (a listing's, the quick print's), which
        builds the bundle's own.
    :return: A verdict's figures, or None where it has no change or interval to state (it is untested, or no
        contrast of the bundle is its).
    :raises ValueError: ``forms`` were built from another bundle.
    """
    page = forms if forms is not None else PageForms.of_bundle(bundle)
    if page.bundle is not bundle:
        raise ValueError("an aspect page's forms were handed in beside a bundle they were not built from")
    surface = bundle_decision_surface(bundle)
    rulers = bundle_rulers(bundle)
    tested = _tested(bundle)

    def figures(verdict: Verdict) -> str | None:
        found = tested.get((verdict.variant_key, verdict.name, verdict.reading, verdict.aspect))
        if found is None:
            return None
        comparison, family = found
        by_direction = comparison.basis == "direction"
        # A quick comparison's row that can claim nothing is drawn no interval: its proof says why, and its figures stand.
        waits = comparison.held_back is not None and comparison.evidence_better is not None
        if verdict.control is None or comparison.delta is None or (comparison.interval is None and not waits):
            return None
        if comparison.control.mean is None or comparison.contrast.mean is None:
            return None
        ruler = rulers.of(comparison.name, comparison.reading)
        # The figures as the contrasts table prints them: each reading's one set, whichever surface states it.
        places = page.contrast_places(comparison.name, comparison.reading)
        sides = [
            (verdict.control, *_side_reading(bundle, surface, comparison, comparison.control, ruler, page, places)),
            (verdict.arm, *_side_reading(bundle, surface, comparison, comparison.contrast, ruler, page, places)),
        ]
        said = [_sides_sentence(sides, verdict.heading, comparison.reading)]
        paired = (
            comparison.test == "paired" and not comparison.control.n_left_out and not comparison.contrast.n_left_out
        )
        own = comparison_change(bundle, comparison)
        # A reading the bet read states no luck in its sentences: its evidence, and what that decided, stand in its place.
        luck = own if comparison.evidence_better is None else None
        ranged = own.range if own is not None else None
        margined = _contrast_margin(bundle, comparison) is not None
        likely = ranged if luck is not None and not margined else None
        drawn = likely or comparison.interval
        allows = (
            ""
            if drawn is None
            else page.ruled_allows(
                verdict.arm,
                ruler,
                drawn,
                places=places,
                higher_is_better=comparison.higher_is_better,
                measure=comparison.name,
                kind=comparison.reading,
                named=(
                    _RANGE_SAID
                    if ranged == drawn
                    else _INTERVAL_SAID
                    if ranged is None or margined
                    else f"The {_CALLED_ON}"
                ),
                # Beside the advice, which says whole points.
                whole=comparison.evidence_better is not None,
            )
        )
        if _unvaried_means(surface, comparison) is not None:
            # Neither arm varied, so the table draws no interval, and the sentence claims none either.
            allows = "Neither arm varied over these cases, so no interval is drawn on the change."
        if paired and arms_tie_on(bundle, comparison.name):
            # Every version reads it alike, so one figure stands for each, and the range says how far apart they may be.
            return f"{_tied_sentence(sides[0], verdict.heading, comparison.reading)} {allows}".rstrip()
        if comparison.evidence_better is not None and comparison.evidence_worse is not None and paired:
            # A reading the bet read leads on where the arm stands: its estimate, the interval, then the evidence for
            # each side it is graded on, and the counts it rests on last.
            side = standing_side(comparison.delta, higher_is_better=comparison.higher_is_better)
            size = page.ruled_change_size(
                ruler, comparison.delta, places=places, measure=comparison.name, kind=comparison.reading
            )
            unit = "" if ruler.unit != PERCENT else " point" if size == "1" else " points"
            # A call says the evidence it was made at, in its words, and what it has come to since decides nothing. Where the
            # cases disagree, the evidence is of the later ones alone.
            evidence = (
                []
                if comparison.decided_at_cases is not None or comparison.held_back == "disagree"
                else _evidence_sentences(
                    comparison,
                    verdict,
                    page,
                    # That bet leans no way, so its evidence never points the other way from the question.
                    lean=family.lean if family.primary and not by_direction else None,
                    bar=_proof_bar(family, comparison),
                    together=tested_together(family, comparison),
                )
            )
            lead = [
                estimate_sentence(
                    side, verdict.arm, verdict.control, cases=comparison.control.n_cases, size=f"{size}{unit}"
                ),
                allows,
                *evidence,
            ]
            return " ".join(sentence for sentence in [*lead, *said] if sentence)
        if luck is not None and comparison.verdict != "not_separated" and not luck.opposed and comparison.delta:
            # An undecided contrast's own words say its luck; a decided one's say what called it.
            said.insert(0, luck.inside_margin if comparison.verdict == "equivalent" else luck.alone)
        if paired and luck is not None and comparison.verdict == "not_separated":
            size = page.ruled_change_size(
                ruler, comparison.delta, places=places, measure=comparison.name, kind=comparison.reading
            )
            unit = "" if ruler.unit != PERCENT else " point" if size == "1" else " points"
            side = standing_side(comparison.delta, higher_is_better=comparison.higher_is_better)
            stands = estimate_sentence(
                side, verdict.arm, verdict.control, cases=comparison.control.n_cases, size=f"{size}{unit}"
            )
            said += [stands, allows]
        elif paired:
            said.append(f"Over {comparison.control.n_cases} paired cases, {allows[:1].lower()}{allows[1:]}")
        else:
            said += [f"The test read {_comparison_cases(bundle, comparison, noun=' cases')}.", allows]
        return " ".join(sentence for sentence in said if sentence)

    return figures


class ContrastStanding(NamedTuple):
    """What a contrast came to in parts, for a page whose first lines say several a line
    (:mod:`~threetears.evals.analysis.report.campaign.lead`) and so none in a sentence of its own.

    :ivar levels: The control's figure and the arm's, as the contrasts table prints them; None where either has none.
    :ivar luck: The luck of its change; None where it holds none.
    :ivar withheld: Why nothing is claimed of it (``Contrast.luck_withheld``); None where it is judged.
    :ivar margin: The size of the margin its arm is shown inside, as declared, where the campaign accepts that drop; empty
        where it accepts none.
    :ivar in_points: Whether that margin is in points.
    :ivar added: What its words add to the decision, the margin left out, opening on its own space or stop
        (`` (3 trials left out)``); empty for nothing.
    """

    levels: tuple[str, str] | None
    luck: ChangeLuck | None
    withheld: str | None
    margin: str
    in_points: bool
    added: str


def contrast_standing(
    bundle: AnalysisContextBundle, *, forms: PageForms | None = None
) -> Callable[[Verdict], ContrastStanding]:
    """What each contrast verdict over ``bundle`` came to, in parts, each figure at the contrasts table's precision.

    :param bundle: The aspect's evidence.
    :param forms: The aspect page's forms, built once for the page; None builds the bundle's own.
    :return: A contrast verdict's standing.
    :raises ValueError: ``forms`` were built from another bundle.
    """
    page = forms if forms is not None else PageForms.of_bundle(bundle)
    if page.bundle is not bundle:
        raise ValueError("an aspect page's forms were handed in beside a bundle they were not built from")
    surface, rulers, tested = bundle_decision_surface(bundle), bundle_rulers(bundle), _tested(bundle)

    def standing(verdict: Verdict) -> ContrastStanding:
        found = tested.get((verdict.variant_key, verdict.name, verdict.reading, verdict.aspect))
        if found is None:
            return ContrastStanding(None, None, None, "", False, "")
        comparison, _ = found
        ruler = rulers.of(comparison.name, comparison.reading)
        levels = None
        if comparison.control.mean is not None and comparison.contrast.mean is not None:
            places = page.contrast_places(comparison.name, comparison.reading)
            control, arm = (
                _side_reading(bundle, surface, comparison, side, ruler, page, places)[0]
                for side in (comparison.control, comparison.contrast)
            )
            levels = (control, arm)
        luck = comparison_change(bundle, comparison)
        inside = verdict.outcome == "equivalent"
        added = _added_words(
            comparison,
            None if inside else _contrast_margin(bundle, comparison),
            verdict.heading,
            ruler,
            page,
            by_luck=luck is not None,
        )
        return ContrastStanding(
            levels=levels,
            luck=luck,
            withheld=luck_withheld(bundle, comparison) if luck is None else None,
            margin=_accepted_size(bundle, verdict, comparison, ruler, page) if inside else "",
            in_points=ruler.unit == PERCENT,
            added=added,
        )

    return standing


def _accepted_size(
    bundle: AnalysisContextBundle,
    verdict: Verdict,
    comparison: FamilyComparison,
    ruler: MeasureRuler,
    page: PageForms,
) -> str:
    """The size of the margin a contrast is shown inside, as it was declared: a whole one keeps no decimal the changes
    beside it take. Empty where the campaign accepts no drop on its reading, or it has too few cases to be called."""
    if verdict.margin is None or accepted_drop(bundle, comparison) is None or PageForms.small_n(comparison) is not None:
        return ""
    return page.in_unit(
        verdict.margin * ruler.factor,
        delta_unit(ruler.unit),
        role="declared",
        measure=comparison.name,
        kind=comparison.reading,
    ).digits


def contrast_advice(
    bundle: AnalysisContextBundle, *, forms: PageForms | None = None, on: str = ""
) -> Callable[[Sequence[Verdict]], Advised | None]:
    """The advice line over ``bundle``'s contrasts on the reading fixed in advance
    (:func:`~threetears.evals.analysis.report.verdict.advised_verdicts`), said above their proof: what to do, read off
    each contrast's stored ``advice`` (:func:`~threetears.evals.analysis.stats.advice_path`), in the advice's words
    (:func:`~threetears.evals.analysis.report.words.advice_words`) with at most one caveat, the one that matters most:

    - **switch**, to the arm advised whose estimate is best: how far behind the control it could be at worst (the
      interval's low end), or the gain the low end still holds. A switch takes less evidence than a call, so one advised on a
      gap not called better says in the same sentence that it could still be luck. On a question with a margin the advice
      rests on the margin and not on the gap: it says what the margin's own test shows
      (:func:`~threetears.evals.analysis.report.words.advice_margin_words`), and leaves how far behind the arm could be to
      the likely range after it, so one gap has one worst case. Where that arm breached a guardrail the line opens on the
      breach and says which reading alone the advice is on, since a reader may stop there (owner, 2026-12-26): ``v2 breaches
      the Safe score guardrail. Advice on Right score alone: switch to v2.``;
    - **keep**, where no arm is advised: on a question with a margin, that the leading arm could be worse by more than it;
      otherwise where the leading arm stands, and, where it is ahead, the bar a switch needs beside its evidence.

    Never "not enough to say": with a control in place a tie keeps it, and where every arm reads the advised reading
    alike (:func:`~threetears.evals.analysis.report.verdict.arms_tie_on`), the action is said alone (``Advice: keep
    v1.``), with no caveat saying the tie. A contrast that no bet read, on a question (an engine campaign's), is given
    no advice and says what to read instead (:data:`DECIDE_BY_PROOF_SENTENCE`); one with neither says nothing.

    :param bundle: The aspect's evidence.
    :param forms: The aspect page's forms, built once for the page; None builds the bundle's own.
    :param on: The aspect the advice is on, opening on its space (`` on billing``), for a page of several; there an
        aspect no bet read says nothing, since the page's lead is the proof already. Empty on a page of one aspect.
    :return: The advice over the verdicts given, or None where there is none to say.
    :raises ValueError: ``forms`` were built from another bundle.
    """
    page = forms if forms is not None else PageForms.of_bundle(bundle)
    if page.bundle is not bundle:
        raise ValueError("an aspect page's forms were handed in beside a bundle they were not built from")
    rulers = bundle_rulers(bundle)
    tested = _tested(bundle)

    def size(comparison: FamilyComparison, change: float, *, whole: bool = False) -> str:
        ruler = rulers.of(comparison.name, comparison.reading)
        places = page.contrast_places(comparison.name, comparison.reading)
        if whole and ruler.unit == PERCENT and places is not None:
            places = places._replace(change=0)
        said = page.ruled_change_size(ruler, change, places=places, measure=comparison.name, kind=comparison.reading)
        return f"{said}{'' if ruler.unit != PERCENT else ' point' if said == '1' else ' points'}"

    def advise(led: Sequence[Verdict]) -> Advised | None:
        found = [
            (verdict, *hit)
            for verdict in led
            if verdict.control is not None
            and (hit := tested.get((verdict.variant_key, verdict.name, verdict.reading, verdict.aspect))) is not None
        ]
        read = [(verdict, comparison, family) for verdict, comparison, family in found if comparison.advice is not None]
        if not read:
            # An engine campaign's: no bet read any of its families, so nothing keeps a running evidence.
            engine = not any(read_by_bet(family) for family in bundle.multiple_comparisons.families)
            tested_once = any(comparison.p_raw is not None for _, comparison, _ in found)
            proof = engine and tested_once and bundle.question_declared and not on
            return Advised(DECIDE_BY_PROOF_SENTENCE) if proof else None

        def gain(entry: tuple[Verdict, FamilyComparison, ComparisonFamily]) -> float:
            delta = entry[1].delta or 0.0
            return delta if entry[1].higher_is_better else -delta

        switching = [entry for entry in read if entry[1].advice == "switch"]
        verdict, comparison, family = max(switching or read, key=gain)
        assert verdict.control is not None
        # The margin the advice read, as it read it: the asked question's own, on the reading's range.
        declared = bundle.declared
        points = declared.margin if declared is not None and bundle.question_declared else None
        # The interval's low end on the better side, and the margin a question with one allows below the control.
        low = _margin_worst(bundle, comparison)
        if low is None and comparison.interval is not None:
            low = comparison.interval[0] if comparison.higher_is_better else -comparison.interval[1]
        scale = reading_range((comparison.reading, comparison.name), bundle.measure_catalog, bundle.judged_measures)
        margin = None if points is None or scale is None else question_margin(points, scale)
        past = margin is not None and low is not None and low < -margin
        accepted = None
        if points is not None and margin is not None and scale is not None:
            rate = rulers.of(comparison.name, comparison.reading).unit == PERCENT
            ends = interval_beside(page.declared(scale[0]).text, page.declared(scale[1]).text)
            accepted = Accepted(
                # The margin as it was declared: a whole one keeps no decimal the changes beside it take.
                size(comparison, margin, whole=rate and float(points).is_integer()),
                "" if rate else f" ({page.declared(points).text}% of its {ends} scale)",
            )
        lead = gain((verdict, comparison, family))
        # What holds a row back is the caveat that matters most.
        if comparison.held_back == "lost" and not switching and (margin is not None or lead > 0):
            action = advice_words("keep", verdict.arm, verdict.control, on=on)
            return Advised(f"{action} {advice_lost_words(verdict.arm, accepted=accepted)}")
        if comparison.held_back == "disagree" and (
            margin is None or not interval_holds(comparison.bounded_interval, comparison.delta)
        ):
            return Advised(f"{advice_words('keep', verdict.arm, verdict.control, on=on)} {ADVICE_CASES_DISAGREE}")
        if switching:
            # A question with a margin is answered by the margin's own reading, and its caveat says how far that reaches.
            uncalled = margin is None and comparison.verdict != "improved"
            breach = breach_said(bundle, verdict.variant_key, verdict.arm)
            alone = None if breach is None else verdict.heading
            action = advice_words("switch", verdict.arm, verdict.control, on=on, uncalled=uncalled, alone=alone)
            opening = Advised(
                action if breach is None else f"{breach}{on}. {action}",
                None if breach is None else verdict.variant_key,
            )

            def noting(caveat: str) -> Advised:
                return opening._replace(said=f"{opening.said} {caveat}")

            if (fallen := _fallen_since(comparison, family, page)) is not None:
                return noting(fallen)
            if comparison.held_back == "lost" and accepted is not None and not past:
                # Its graded trials alone may put it ahead at worst, which the others leave open.
                return noting(advice_lost_words(verdict.arm, accepted=accepted, switching=True))
            if low is None:
                return opening
            if accepted is not None and comparison.verdict != "improved":
                worse = comparison.verdict == "regressed"
                return noting(advice_margin_words(verdict.arm, accepted, shown=not past, worse=worse, keep=False))
            at_worst = _worst_case(page, rulers.of(comparison.name, comparison.reading), low, past=None)
            worst = size(comparison, abs(at_worst), whole=True)
            # A low end that prints as no change at all reads level, never "0 points behind".
            side = "level" if worst.split(" ")[0] in ("0", "$0") else standing_side(at_worst, higher_is_better=True)
            return noting(advice_worst_words(side, verdict.control, worst))
        action = advice_words("keep", verdict.arm, verdict.control, on=on)
        if arms_tie_on(bundle, comparison.name) and not past:
            # Every arm reads the advised reading alike: where an arm stands beside the control is the tie, true but
            # obvious (owner, 2026-12-10), so the action is said alone. A margin the arm could still be past is not: it is
            # why the control is kept.
            return Advised(action)
        if past and accepted is not None:
            caveat = advice_margin_words(verdict.arm, accepted, shown=False, worse=False, keep=True)
            return Advised(f"{action} {caveat}")
        evidence = comparison.evidence_better
        bar = family.advice_bar
        if evidence is None or bar is None:
            return Advised(action)
        together = tested_together(family, comparison)
        # An analysis stored while the bar counted the arms alone keeps the bar it holds.
        counted = bar in {step * together for step in ADVICE_BARS.values()}
        advised = together if counted else sum(1 for one in family.comparisons if one.advice is not None)
        caveat = advice_held_words(
            standing_side(gain((verdict, comparison, family)), higher_is_better=True),
            verdict.arm,
            grade=evidence_grade(evidence, together=together),
            figure=page.multiple(min(evidence, _EVIDENCE_SHOWN_TO)).text,
            bar=page.declared(bar).text,
            hard=bar / max(1, advised) >= EVIDENCE_STEPS[1],
        )
        return Advised(f"{action} {caveat}")

    return advise


def _fallen_since(comparison: FamilyComparison, family: ComparisonFamily, forms: PageForms) -> str | None:
    """What a switch says of itself where its evidence reached the bar and has fallen under it since, so that the action
    and the evidence printed under it are not left to contradict each other; None where it still stands at the bar, or the
    row has been called better."""
    now, bar, cases = comparison.evidence_better, family.advice_bar, comparison.advised_at_cases
    if now is None or bar is None or cases is None or now >= bar or comparison.verdict == "improved":
        return None
    return advice_fallen_words(forms.declared(bar).text, cases)


#: The largest e-value a sentence states as a figure; past it the evidence is said to be over it, since a bet's capital
#: on a few dozen agreeing cases runs to many digits that say nothing a reader acts on.
_EVIDENCE_SHOWN_TO = 1000.0


def _worst_case(page: PageForms, ruler: MeasureRuler, low: float, *, past: float | None) -> float:
    """How far from the control the arm is at worst, as the print says it: on a rate the nearest whole point, as its interval
    reads beside it, and the next one down where that would hide that it is ``past`` the margin allowed."""
    if ruler.unit != PERCENT:
        return low
    points = low * ruler.factor
    whole = float(page.whole_points(points).digits)
    if past is not None and whole >= -past * ruler.factor:
        whole = float(math.floor(points))
    return whole / ruler.factor


def _margin_worst(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> float | None:
    """How far on the worse side of the control, below zero, a yes/no reading the advice is on could be, by the test that
    reads the question's margin. "No worse than a margin" is a claim about the mean, so it is read off the interval of the
    bet that decides it, never off the one drawn for better or worse. None on any other reading, whose one interval
    serves both, on a question with no margin, on an arm called better, whose own interval says it is no worse at all, and
    where the cases disagree on that test too."""
    margined = bundle.question_declared and bundle.declared is not None and bundle.declared.margin is not None
    if (
        not margined
        or comparison.basis != "direction"
        or comparison.advice is None
        or comparison.verdict == "improved"
        or comparison.bounded_interval is None
        or not interval_holds(comparison.bounded_interval, comparison.delta)
    ):
        return None
    low, high = comparison.bounded_interval
    return low if comparison.higher_is_better else -high


def _margin_test_lines(
    bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], rulers: Rulers, forms: PageForms
) -> list[str]:
    """How far behind the control the margin's own test leaves each arm, where its row draws a yes/no reading by its own bet
    and that test reaches past the control: the figure "no worse than a margin" is read off, which is never the range beside
    it."""
    typed = iter(verdicts)
    lines = []
    for family in bundle.multiple_comparisons.families:
        for comparison in family.comparisons:
            verdict = next(typed)
            worst = _margin_worst(bundle, comparison)
            if worst is None or worst >= 0:
                continue
            ruler = rulers.of(comparison.name, comparison.reading)
            places = forms.contrast_places(comparison.name, comparison.reading)
            accepted = accepted_drop(bundle, comparison)
            past = accepted if accepted is not None and worst < -accepted else None
            size = forms.ruled_change_size(
                ruler,
                _worst_case(forms, ruler, worst, past=past),
                places=None if places is None else places._replace(change=0),
                measure=comparison.name,
                kind=comparison.reading,
            )
            unit = "" if ruler.unit != PERCENT else " point" if size == "1" else " points"
            lines.append(margin_test_words(verdict.arm, f"{size}{unit}"))
    return lines


def _proof_bar(family: ComparisonFamily, comparison: FamilyComparison) -> float | None:
    """The evidence for the better side a question's undecided primary needs to be proven, on the scale its evidence is
    printed on: the figure at which the bet's tilted capital (staked :data:`DECLARED_DIRECTION_SHARE` toward the better
    side the question asks about, the even hedge where none leans) reaches one over the level the first arm under Holm
    is read at, with the evidence the other side holds now. On a yes/no reading it is 20 for each candidate, the bar the
    direction bet decides either side at. None for any other contrast: a decided one, one no evidence would prove as it
    stands (``held_back``), a secondary
    reading, a question that leans toward worse (a gate, whose proof is of no worse), or one no bet read."""
    if (
        family.primary is None
        or comparison.name != family.primary
        or comparison.reading == "trial"
        or comparison.verdict != "not_separated"
        or comparison.held_back is not None
        or comparison.evidence_better is None
        or comparison.evidence_worse is None
    ):
        return None
    if comparison.basis == "direction":
        return family.family_size / family.alpha
    if family.lean == "worse":
        return None
    share = DECLARED_DIRECTION_SHARE if family.lean == "better" else 0.5
    level = family.alpha / max(1, family.family_size)
    return (1.0 / level - (1.0 - share) * comparison.evidence_worse) / share


def _evidence_sentences(
    comparison: FamilyComparison,
    verdict: Verdict,
    forms: PageForms,
    *,
    lean: Literal["better", "worse"] | None = None,
    bar: float | None = None,
    together: int = 1,
) -> list[str]:
    """The graded evidence a bet-read contrast holds now: for the side its estimate leans to (better where it is
    level), then for the other side where it reaches the first grade's step, each in its grade's word
    (:func:`~threetears.evals.analysis.style.evidence_grade`) and with its e-value. Where the question leans one way
    (``lean``) and the evidence the estimate leans to points the other, it says so: an interval wholly on that side with
    strong evidence is never left to read as an answer to the question. A question's undecided primary says, after its
    evidence for the better side, what proving it needs (``bar``, :func:`_proof_bar`; :func:`proof_bar_words`); on a
    yes/no reading the direction bet decides, after the side its estimate leans to, since that bet decides either side at
    one bar. ``together`` is how many times over each grade's step is
    (:func:`~threetears.evals.analysis.bundle.comparisons.tested_together`)."""
    better, worse = comparison.evidence_better, comparison.evidence_worse
    if better is None or worse is None:
        return []
    leaning = (
        "worse"
        if standing_side(comparison.delta, higher_is_better=comparison.higher_is_better) == "behind"
        else "better"
    )
    order = (("better", better), ("worse", worse)) if leaning == "better" else (("worse", worse), ("better", better))
    said = []
    for index, (side, evidence) in enumerate(order):
        if index and evidence < EVIDENCE_STEPS[0] * together:
            continue
        shown = min(evidence, _EVIDENCE_SHOWN_TO)
        figure = forms.multiple(shown).text
        sentence = evidence_sentence(
            verdict.arm,
            "better" if side == "better" else "worse",
            evidence_grade(evidence, together=together),
            f"over {figure}" if evidence > _EVIDENCE_SHOWN_TO else figure,
            against_question=lean is not None and side != lean and evidence >= EVIDENCE_STEPS[0],
        )
        either_side = comparison.basis == "direction" and not index
        if bar is not None and (either_side or side == "better") and not (lean is not None and side != lean):
            sentence = sentence.removesuffix(".") + proof_bar_words(forms.multiple(bar).text) + "."
        said.append(sentence)
    return said


def _sides_sentence(sides: Sequence[tuple[str, str, str | None, int | None]], heading: str, reading: str) -> str:
    """Both arms' figures in the reading's own words: the pass rate as what each arm passed (``Of 90 trials each, v1
    passed 73 and v2 88.``); a counted measure as what it was on each arm's trials, in its own verb
    (``Of 90 trials each, Accuracy was right on 90 for v1 and 89 for v2.``), never "passed", which is the pass rate's;
    one sentence per arm where they ran different trials; a reading that is no rate by its means."""
    (control, control_text, control_passed, control_trials), (arm, arm_text, arm_passed, arm_trials) = sides
    if control_passed is None or control_trials is None or arm_passed is None or arm_trials is None:
        return f"The mean is {control_text} on {control} and {arm_text} on {arm}."
    if reading == "trial":
        if control_trials == arm_trials:
            return f"Of {control_trials} trials each, {control} passed {control_passed} and {arm} {arm_passed}."
        return f"Of {control_trials} trials, {control} passed {control_passed}. Of {arm_trials}, {arm} passed {arm_passed}."
    verb = reading_verb(heading)
    if control_trials == arm_trials:
        return f"Of {control_trials} trials each, {heading} {verb} on {control_passed} for {control} and {arm_passed} for {arm}."
    return (
        f"{heading} {verb} on {control_passed} of {control_trials} trials for {control}. {heading} {verb} on "
        f"{arm_passed} of {arm_trials} for {arm}."
    )


def _tied_sentence(side: tuple[str, str, str | None, int | None], heading: str, reading: str) -> str:
    """The one figure every version reads, in the words :func:`_sides_sentence` says two in: ``Right score was met on 8 of
    20 trials for each.``"""
    _, text, passed, trials = side
    if passed is None or trials is None:
        return f"The mean is {text} on each."
    if reading == "trial":
        return f"Each passed {passed} of {trials} trials."
    return f"{heading} {reading_verb(heading)} on {passed} of {trials} trials for each."


def _side_reading(
    bundle: AnalysisContextBundle,
    surface: DecisionSurface,
    comparison: FamilyComparison,
    side: ComparedCell,
    ruler: MeasureRuler,
    forms: PageForms,
    places: ContrastPlaces | None = None,
) -> tuple[str, str | None, int | None]:
    """One arm's figure on a contrast's reading as the contrasts table prints it, without its own interval, and for a
    rate the trials it passed and the trials it is over: the pass rate's from the scoreboard, a pass/fail measure's
    from the arm's cell; None for each where no count is read."""
    figure, _ = _side_figure(surface, comparison, side)
    text = forms.ruled_level(
        ruler,
        figure if figure is not None else side.mean or 0.0,
        places,
        measure=comparison.name,
        kind=comparison.reading,
    ).text
    if ruler.unit != PERCENT:
        return text, None, None
    if comparison.reading == "trial":
        board = next((row for row in bundle.scoreboard if row.variant_key == side.variant_key), None)
        # An arm the cells keep apart has no one count: its scoreboard's pools the cells this contrast reads one of.
        if board is None or unread_arms(bundle.cells, side.variant_key):
            return text, None, None
        return text, str(board.passed), board.usable
    described = bundle.measure_catalog.get(comparison.name) or METRIC_DESCRIPTORS.get(comparison.name)
    # A share of trials: a pass/fail check, a boolean measure, a classifier's accuracy (its trials' label match), or a
    # goal-state check's rate.
    counted = described is not None and (
        described.pass_fail
        or described.data_type == "boolean"
        or comparison.name == ACCURACY_MEASURE
        or goal_check_of(comparison.name) is not None
    )
    if comparison.reading != "measure" or not counted:
        return text, None, None
    try:
        resolved = resolve_reading(
            surface, cell_ref(side.variant_key, side.apparatus_class_id), comparison.name, comparison.reading
        )
    except UnresolvableReference:
        return text, None, None
    if resolved.n <= 0 or figure != resolved.mean:
        return text, None, None
    passed = forms.hits(resolved.mean, resolved.n, measure=comparison.name, kind=comparison.reading)
    return text, passed.text, resolved.n


def _typed_verdicts(
    bundle: AnalysisContextBundle, forms: PageForms, *, arm_labels: Mapping[str, str] | None = None
) -> list[Verdict]:
    """The guardrails' and the contrasts' typed verdicts over one bundle, each arm by its variant's name (or by
    ``arm_labels``, where a surface names it otherwise), as its page words them, in the page's forms: what its verdict
    line prints, read without laying the page out."""
    surface = bundle_decision_surface(bundle)
    rulers = bundle_rulers(bundle)
    cell_name = _cell_namer(surface, _arm_names(bundle, labels=arm_labels))
    guardrails = guardrail_verdicts(
        surface,
        bundle.guardrails,
        cell_name,
        rulers,
        check_names=bundle.named_checks(),
        case_name=case_namer(bundle),
        forms=forms,
    )
    return [*guardrails, *contrast_verdicts(bundle, surface, arm_labels=arm_labels, forms=forms)]


def _with_scale(heading: str, places: ContrastPlaces | None) -> str:
    """A reading's heading with its score's scale, where it is a score: ``outcome (judged, 1–5)``."""
    if places is None or not places.scale:
        return heading
    if heading.endswith(")"):
        return f"{heading[:-1]}, {places.scale})"
    return f"{heading} ({places.scale})"


def _unvaried_means(surface: DecisionSurface, comparison: FamilyComparison) -> tuple[float, float] | None:
    """Both arms' means on a contrast's reading where neither varied, control first: each arm's own interval is a
    point, so no interval on their change says anything; None where an arm varied, or a side holds no interval of its
    own to tell."""
    means: list[float] = []
    for side in (comparison.control, comparison.contrast):
        if side.n_left_out or comparison.reading not in ("measure", "judged"):
            return None
        try:
            resolved = resolve_reading(
                surface, cell_ref(side.variant_key, side.apparatus_class_id), comparison.name, comparison.reading
            )
        except UnresolvableReference:
            # NOSILENT: a side the surface holds no reading for has no interval of its own to tell; the row keeps its own.
            return None
        if resolved.ci_low is None or resolved.ci_low != resolved.ci_high or resolved.ci_low != resolved.mean:
            return None
        means.append(resolved.mean)
    return means[0], means[1]


def _no_variation(
    surface: DecisionSurface,
    comparison: FamilyComparison,
    ruler: MeasureRuler,
    forms: PageForms,
    places: ContrastPlaces | None,
) -> str | None:
    """The words a contrast's interval reads as where neither arm varied (:func:`_unvaried_means`): ``no variation
    (all 5)``, where both read one figure, each arm's figure at the set's places for levels; None where an arm varied,
    or a side holds no interval of its own to tell."""
    if (means := _unvaried_means(surface, comparison)) is None:
        return None
    said = [
        forms.ruled_level(ruler, mean, places, measure=comparison.name, kind=comparison.reading).text for mean in means
    ]
    texts = list(dict.fromkeys(said))
    return f"no variation (all {texts[0]})" if len(texts) == 1 else f"no variation ({' vs '.join(said)})"


def _comparison_cases(bundle: AnalysisContextBundle, comparison: FamilyComparison, *, noun: str = "") -> str:
    """The cases a contrast's test read; how many each side was read on that it left out, and whether the other side never
    ran them, lost some, failed on them without answering, or answered them and was not read on them; and the trials it
    was read both ways over. ``noun`` follows the count of cases where a sentence says it; a table's heading says it
    already."""
    control, contrast = comparison.control, comparison.contrast
    if comparison.test == "paired":
        text = f"{control.n_cases} paired{noun}"
    else:
        text = (
            f"{contrast.n_cases} vs {control.n_cases}" + (" unpaired" if comparison.test == "unpaired" else "") + noun
        )
    sides = (("arm", contrast), ("control", control))
    # A trial the setup lost ran, so where the other side lost any, its cases may be missing for that.
    lost = {board.variant_key for board in bundle.scoreboard if set(board.lost) - {"pass_unread"}}
    for counts, why in (
        (
            [
                (side, cell.n_left_out - cell.n_left_unread - cell.n_left_failed - cell.n_left_waiting)
                for side, cell in sides
            ],
            "not run, or lost, by the other side"
            if any(
                other.variant_key in lost and cell.n_left_out
                for cell, other in ((contrast, control), (control, contrast))
            )
            else "not run by the other side",
        ),
        (
            [(side, cell.n_left_failed) for side, cell in sides],
            f"the other side failed on {'it' if sum(cell.n_left_failed for _, cell in sides) == 1 else 'them'} without answering",
        ),
        ([(side, cell.n_left_unread) for side, cell in sides], "not read on the other side"),
    ):
        if left_out := [f"{count} of the {side}'s" for side, count in counts if count]:
            text += f"; {' and '.join(left_out)} left out, {why}"
    if waiting := control.n_left_waiting:
        text += f"; {waiting} more both ran, waiting on an earlier case still to run"
    if (unknown := comparison.unknown_passes) is not None:
        unread = [
            f"{count} of the {side}'s {ran} trials"
            for side, count, ran in (
                ("arm", unknown.contrast, unknown.contrast_ran),
                ("control", unknown.control, unknown.control_ran),
            )
            if count
        ]
        text += f"; {' and '.join(unread)} not read"
    return text


def _side_cell(
    surface: DecisionSurface,
    comparison: FamilyComparison,
    side: ComparedCell,
    ruler: MeasureRuler,
    forms: PageForms,
    places: ContrastPlaces | None = None,
    held: JudgedArm | None = None,
) -> TableCell:
    """One arm's figure on a contrast's reading (:func:`_side_text`), carrying the id a finding's figure lands on where
    it is the cell's own, and on a grounded share the bracket's upper end after it as detail (:func:`_placed_text`)."""
    text, figure = _side_text(surface, comparison, side, ruler, forms, places)
    if text is not None and not side.n_left_out:
        # The bracket is over every cell the arm holds, so where the test left some of its cases out the figure is
        # over fewer, and the two are no bracket.
        text += _placed_text(held, ruler, forms, places, measure=comparison.name, kind=comparison.reading)
    cell = _at(TableCell(value=text), surface, side, comparison.name, comparison.reading, figure)
    return forms.of_measure(cell, measure=comparison.name, kind=comparison.reading)


def _lost_text(control: JudgedArm | None, arm: JudgedArm | None) -> str:
    """The cells each side of a claim reading's contrast lost to claim grading (its criterion, or on a groundedness
    reading its ground step alone), said after the cases the test read so a share over fewer cells is never read as
    one over all of them: ``; 6 of the arm's cells lost to claim grading``. Nothing where neither lost one."""
    lost = [
        f"{held.n_claim_lost} of the {side}'s cells"
        for side, held in (("arm", arm), ("control", control))
        if held is not None and held.n_claim_lost
    ]
    return f"; {' and '.join(lost)} lost to claim grading" if lost else ""


def _side_figure(
    surface: DecisionSurface, comparison: FamilyComparison, side: ComparedCell
) -> tuple[float | None, tuple[float, float] | None]:
    """One arm's figure on a contrast's reading, unscaled, with its own interval where the cell has one of some width.

    The figure and its interval are the arm's cell's (:func:`~threetears.evals.analysis.references.resolve_reading`)
    where the test read every case the cell holds, so the pair is one estimate; where cases were left out, or the
    reading is the pass rate, which no cell holds as a measure, the figure is the mean the test read, alone. An
    interval with no width (every case read one figure) is no interval. None for both where the side has no mean.
    """
    if side.mean is None:
        return None, None
    if comparison.reading in ("measure", "judged") and side.n_left_out == 0:
        try:
            resolved = resolve_reading(
                surface, cell_ref(side.variant_key, side.apparatus_class_id), comparison.name, comparison.reading
            )
        except UnresolvableReference:
            resolved = None
        if resolved is not None and resolved.ci_low is not None and resolved.ci_high is not None:
            if resolved.ci_low == resolved.ci_high:
                return resolved.mean, None
            return resolved.mean, (resolved.ci_low, resolved.ci_high)
    return side.mean, None


def _side_text(
    surface: DecisionSurface,
    comparison: FamilyComparison,
    side: ComparedCell,
    ruler: MeasureRuler,
    forms: PageForms,
    places: ContrastPlaces | None = None,
) -> tuple[str | None, float | None]:
    """One arm's figure on a contrast's reading (:func:`_side_figure`), its unit on it, with its own interval where the
    cell has one: ``98.9% (88.1 to 99.7)``, ``2.42 s (2.35 to 2.49)``, at the reading's one precision for levels
    (``places``); the figure alone where the interval has no width: ``5.00``, never ``5 (5 to 5)``.

    :return: The text, and the figure it prints, unscaled; None for both where the side has no mean.
    """
    figure, interval = _side_figure(surface, comparison, side)
    if figure is None:
        return None, None
    text = _unit_on(
        forms.ruled_level(ruler, figure, places, measure=comparison.name, kind=comparison.reading).text, ruler
    )
    if interval is not None:
        text += _interval(
            interval[0], interval[1], ruler, forms, places, measure=comparison.name, kind=comparison.reading
        )
    return text, figure


def _joint_text(family: ComparisonFamily, forms: PageForms) -> str:
    """The level a family's calls hold together, as its plan's sentence states it (:func:`_plan_lines`): its joint one over its
    size, ``95% (adjusted for 11 comparisons)``, else its intervals' own."""
    guarantee = joint_guarantee(family.alpha, family.family_size, corrected=family.interval_level is not None)
    if guarantee is None:
        return _level_text(family.interval_level if family.interval_level is not None else INTERVAL_LEVEL, forms)
    joint, size = guarantee
    return FAMILY_LEVEL_TEMPLATE.format(joint=_level_text(joint, forms), size=size)


def _disclosed(bundle: AnalysisContextBundle, surface: DecisionSurface, family: ComparisonFamily) -> str:
    """A family's disclosure in the page's words: each primary reading it names as the page heads it, and how often it
    calls anything wrongly said not to be shown over the looks taken where it is not (:func:`~threetears.evals.analysis.report.keys.luck.family_unkept`)."""
    said = family.disclosure
    named = {reading: primary_heading(bundle, surface, reading) for reading in family.primary_readings}
    said = said.replace(f"({', '.join(named)})", f"({', '.join(named.values())})")
    # One no contrast carried is named again on its own, where a check's expression is no name either.
    for reading, heading in named.items():
        if goal_check_measure(reading) in bundle.measure_catalog:
            # The whole name alone: a check called ``ok`` is no part of the word "look".
            said = re.sub(rf"(?<!\w){re.escape(reading)}(?!\w)", lambda _, heading=heading: heading, said)  # type: ignore[misc]
    unkept = family_unkept(bundle, family) is not None
    return disclosure_words(disclosure_at_each_look(said) if unkept else said)


def _plan_lines(
    bundle: AnalysisContextBundle,
    surface: DecisionSurface,
    forms: PageForms,
    families: Sequence[ComparisonFamily],
    *,
    held: str = CALLS_HELD,
) -> list[str]:
    """Per family of ``families`` (a table's) not shown to hold its level over the looks taken (:func:`~threetears.evals.analysis.report.keys.luck.family_unkept`),
    the sentence stating that level with its condition
    (:func:`~threetears.evals.analysis.report.keys.vocabulary.plan_condition`): within the plan, the readings whose
    test is not shown to keep it; past the plan, or with more looks possible, every reading of the family."""
    lines = []
    for family in families:
        if (unkept := family_unkept(bundle, family)) is None:
            continue
        named = [
            reading_heading(
                surface,
                comparison.name,
                comparison.reading,
                declared=bundle.reading_label(comparison.name, comparison.reading),
            )
            for comparison in family.comparisons
            if comparison.interval_basis is not None
            and comparison.interval_basis != "direction"
            # prose-canary: allow — UnkeptPlan.why is a Literal code decides (sized among them), not a model's
            and (unkept.why != "sized" or comparison.interval_basis in unkept.tests)
        ]
        if not named:
            # No comparison of the family draws an interval, so there is no level to state.
            continue
        # The joint level, or a family of one's: under a plan its 1 − α, never its interval's level at each look.
        joint = family.family_size > 1 or family.look_alpha is None
        level = _joint_text(family, forms) if joint else _level_text(1 - family.alpha, forms)
        lines.append(plan_condition(level, unkept, list(dict.fromkeys(named)), held=held))
    return lines


def _contrast_margin(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> float | None:
    """The margin a contrast's reading has: its equivalence margin, or the margin no equivalence test could read. Where the
    aspect accepts a drop on it (:func:`accepted_drop`) it is that drop, where that is what the contrast came to; on one it
    did not decide, the campaign's own table draws it."""
    accepted = accepted_drop(bundle, comparison)
    if accepted is not None and (comparison.within_margin or comparison.verdict == "equivalent"):
        return accepted
    if comparison.equivalence_margin is not None:
        return comparison.equivalence_margin
    if comparison.reading != "measure":
        return None
    descriptor = bundle.measure_catalog.get(comparison.name)
    if descriptor is not None and descriptor.materiality_threshold is not None:
        return descriptor.materiality_threshold
    return bundle.run_margins.get(comparison.name)


def accepted_drop(bundle: AnalysisContextBundle, comparison: FamilyComparison) -> float | None:
    """The drop the aspect accepts on a comparison, in its reading's units: on the pass rate its campaign is decided on, and
    on the reading a quick comparison's question is asked of. None for any other comparison, and where the aspect accepts
    none."""
    declared, decided = bundle.declared, decided_family(bundle)
    if declared is None or declared.margin is None:
        return None
    if decided is None:
        scale = reading_range((comparison.reading, comparison.name), bundle.measure_catalog, bundle.judged_measures)
        asked = bundle.question_declared and comparison.advice is not None and scale is not None
        return question_margin(declared.margin, scale) if asked and scale is not None else None
    if comparison not in decided.comparisons:
        return None
    return declared.margin / 100 if comparison.reading == "trial" or comparison.whole_pass else None


def _margin_text(margin: float, ruler: MeasureRuler, forms: PageForms, comparison: FamilyComparison) -> str:
    """A margin as the row's reading is stated: on its measure's one ruler, in the unit a change in it is stated in. The
    drop an aspect accepts (:func:`_accepted_drop`), which no measure or run declares, bounds one side alone."""
    declared = forms.in_unit(
        margin * ruler.factor,
        delta_unit(ruler.unit),
        role="declared",
        measure=comparison.name,
        kind=comparison.reading,
    )
    return declared.text if comparison.margin_source is None else f"±{declared.text}"


def _immaterial_words(
    margin: float | None, heading: str, ruler: MeasureRuler, forms: PageForms, comparison: FamilyComparison
) -> str:
    """The caveat an immaterial row carries, naming the margin it was read against and the reading it is on."""
    where = (
        "the margin declared on it"
        if margin is None
        else f"the margin of {_margin_text(margin, ruler, forms, comparison)} on {heading}"
    )
    return f"; immaterial: the observed delta is inside {where}, which does not show the true difference is that small"


def _contrast_reason(comparison: FamilyComparison, *, accepts: bool) -> tuple[VerdictReason, str | None]:
    """Why a contrast's verdict is what it is, as a code and, where there is more to say, in the page's words (a
    stored reason reworded by :func:`~threetears.evals.analysis.report.words.reason_words`). ``accepts`` is whether its
    aspect accepts a drop on it (:func:`accepted_drop`), which no test of its own then reads."""
    if comparison.verdict == "untested":
        return "untestable", reason_words(comparison.untested_reason)
    if comparison.within_margin:
        return "inside_margin", None
    if comparison.verdict in ("improved", "regressed"):
        return "separated", None
    if comparison.verdict == "equivalent":
        return "inside_margin", None
    if comparison.failed_left_out:
        return "failed_left_out", reason_words(comparison.not_separated_reason)
    if accepts:
        # Nothing is read of one its campaign holds back, against the margin or against zero.
        code: VerdictReason = "not_inside_margin" if comparison.held_back is None else "margin_untested"
        return code, reason_words(comparison.not_separated_reason)
    if comparison.margin_source is None:
        return "no_margin", reason_words(comparison.not_separated_reason)
    if comparison.equivalence_p_adjusted is None:
        return "margin_untested", reason_words(
            comparison.not_separated_reason or comparison.equivalence_untested_reason
        ) or "the test was unpaired, and the equivalence test reads only cases both arms ran"
    return "not_inside_margin", reason_words(comparison.not_separated_reason)


def _nothing_graded_why(comparison: FamilyComparison, silent: frozenset[str], named: str, control: str) -> str | None:
    """Why the bundle left a contrast against an arm that answered nothing untested, naming the arm as the page does
    (:func:`~threetears.evals.analysis.report.verdict.answered_nothing`): ``b failed on every case without answering, so
    no answer of its was graded``, where the bundle's reason says ``the arm``; None where the bundle tested it, or both of
    its arms answered. A runner's raise is stored as a miss, so a test there would read the raise as a drop."""
    if comparison.verdict != "untested":
        return None
    sides = [
        name
        for name, key in ((named, comparison.contrast.variant_key), (control, comparison.control.variant_key))
        if key in silent
    ]
    if not sides:
        return None
    if len(sides) == 2:
        return f"{named} and {control} each failed on every case without answering, so no answer of theirs was graded"
    return f"{sides[0]} failed on every case without answering, so no answer of its was graded"


def contrast_verdicts(
    bundle: AnalysisContextBundle,
    surface: DecisionSurface,
    *,
    arm_labels: Mapping[str, str] | None = None,
    forms: PageForms,
    exploratory: bool = False,
) -> list[Verdict]:
    """Each contrast the bundle tested against the control as a typed verdict, in the contrasts table's row order.

    A contrast with fewer than :data:`MIN_CASES` cases on either side is printed ``not tested (n=N)``: its typed
    outcome is the test's, and the words state no difference, as a rate on so few cases states none. ``arm_labels``
    name the arms as :func:`build_code_only_report` does; ``forms`` are the aspect page's
    (:meth:`~threetears.evals.analysis.report.forms.PageForms.of_bundle`), which state each margin the words name.
    ``exploratory`` reads the aspect's leads (``MultipleComparisons.exploratory``) instead, for the page's exploratory
    table alone: no verdict line, first screen or call reads a lead.

    A contrast against an arm that answered nothing is ``untested`` in the bundle, whose reason names the side
    (``the arm``); its verdict names the arm as the page does (:func:`_nothing_graded_why`). Its runner's raises are
    stored as misses, so a test's figure would be the raise, never a drop, and no gate fails on it.
    """
    arm = _cell_namer(surface, _arm_names(bundle, labels=arm_labels))
    rulers = bundle_rulers(bundle)
    silent = answered_nothing(bundle)
    verdicts = []
    leads = bundle.multiple_comparisons.exploratory
    for family in ([leads] if leads is not None else []) if exploratory else bundle.multiple_comparisons.families:
        for comparison in family.comparisons:
            heading = reading_heading(
                surface,
                comparison.name,
                comparison.reading,
                declared=bundle.reading_label(comparison.name, comparison.reading),
            )
            margin = _contrast_margin(bundle, comparison)
            ruler = rulers.of(comparison.name, comparison.reading)
            accepted = accepted_drop(bundle, comparison)
            reason, detail = _contrast_reason(comparison, accepts=accepted is not None)
            named = arm(comparison.contrast.variant_key, comparison.contrast.apparatus_class_id)
            control = arm(comparison.control.variant_key, comparison.control.apparatus_class_id)
            # Shown worse and shown inside the margin: the build is judged by the margin, and the words say both.
            outcome: ComparisonVerdict = "equivalent" if comparison.within_margin else comparison.verdict
            small = PageForms.small_n(comparison)
            if (nothing := _nothing_graded_why(comparison, silent, named, control)) is not None:
                detail = nothing
                words = f"not tested ({nothing})"
            elif small is not None:
                reason = "too_few_cases"
                detail = f"{small} case{'' if small == 1 else 's'}, under the {MIN_CASES} a rate needs"
                words = f"not tested (n={small})"
            else:
                primary = comparison.name == family.primary and comparison.reading != "trial"
                words = _contrast_words(
                    bundle,
                    comparison,
                    (named, control),
                    margin,
                    heading,
                    ruler,
                    forms,
                    on_its_bet=_on_its_bet(family, comparison),
                    provable=primary,
                    decided=family.decided_by is not None or accepted is not None,
                    instead=decided_instead(bundle) if _beside_its_primary(family, comparison) else None,
                )
            luck = comparison_change(bundle, comparison) if nothing is None and small is None else None
            verdicts.append(
                Verdict(
                    kind="contrast",
                    outcome=outcome,
                    reason=reason,
                    reason_detail=detail,
                    reading=comparison.reading,
                    name=comparison.name,
                    heading=heading,
                    arm=named,
                    variant_key=comparison.contrast.variant_key,
                    apparatus_class_id=comparison.contrast.apparatus_class_id,
                    control=control,
                    aspect=family.aspect,
                    # Nothing was compared with an arm that answered nothing, so no figure of a test is stated.
                    delta=None if nothing else comparison.delta,
                    interval=None if nothing else comparison.interval,
                    interval_level=(comparison.interval_level or family.interval_level)
                    if comparison.interval is not None and not nothing
                    else None,
                    p_adjusted=None if nothing else comparison.p_adjusted,
                    margin=margin if accepted is None else accepted,
                    margin_source="campaign" if accepted is not None else comparison.margin_source,
                    materiality=None if nothing else comparison.materiality,
                    luck=luck.luck if luck is not None else None,
                    shown_worse=comparison.within_margin,
                    margin_after_results=accepted is not None
                    and any(late.criterion == "margin" for late in bundle.reading_scope.late_criteria),
                    strong_evidence_worse=small is None and _strong_evidence_worse(family, comparison),
                    words=words,
                )
            )
    return verdicts


def _strong_evidence_worse(family: ComparisonFamily, comparison: FamilyComparison) -> bool:
    """Whether an undecided contrast is advised against on strong evidence: its advice is to keep the control, and its
    evidence that the arm is worse is what the page calls strong (:data:`~threetears.evals.analysis.stats.EVIDENCE_STEPS`,
    as many times over as :func:`~threetears.evals.analysis.bundle.comparisons.tested_together` says). A gate on this fails a
    build only where the print calls it so, not everywhere it does: a yes/no reading's own verdict calls such a drop, and a
    reading no advice is on, as the second score a first line turns to when the first ties, can print "strong" and pass.
    Evidence reaches a figure by chance at most one time in it, so over every arm together that is a build whose arms are all
    the control at most one time in ten."""
    if comparison.basis == "direction" or comparison.held_back is not None:
        # Its verdict already calls the drop this was added to catch, at evidence that luck alone seldom reaches; and one
        # that can claim nothing fails no build on what it would have claimed.
        return False
    return (
        comparison.verdict == "not_separated"
        and comparison.advice == "keep"
        and comparison.evidence_worse is not None
        and comparison.evidence_worse >= EVIDENCE_STEPS[1] * tested_together(family, comparison)
    )


def _on_its_bet(family: ComparisonFamily, comparison: FamilyComparison) -> bool:
    """Whether an undecided contrast is said by where the arm stands: a bet read it, or it is a lead beside the reading its
    family is decided on (:func:`_beside_its_primary`)."""
    return comparison.verdict == "not_separated" and (
        comparison.evidence_better is not None or _beside_its_primary(family, comparison)
    )


def _beside_its_primary(family: ComparisonFamily, comparison: FamilyComparison) -> bool:
    """Whether a contrast is a lead beside the one reading its family is decided on."""
    return family.primary is not None and (comparison.name != family.primary or comparison.reading == "trial")


def _verdict_cell(
    verdict: Verdict,
    comparison: FamilyComparison,
    family: ComparisonFamily,
    luck: ChangeLuck | None,
    added: str,
    *,
    withheld: str | None,
    instead: str | None,
) -> str:
    """What a contrast came to as the contrasts table's cell says it, the arms left to the row's own columns: by its
    luck where it holds one, the luck column beside it holding the figure; else that it is undecided, or what it is
    called. A contrast its bet speaks for keeps its whole words, and one that is a lead beside the reading its question is
    decided on (``instead``) names that reading.

    :param verdict: The contrast's verdict.
    :param comparison: The comparison it was read from.
    :param family: Its family.
    :param luck: What its change comes to by luck; None where it holds none.
    :param added: What its words add to the decision (:func:`_added_words`).
    :param withheld: Why it is given no luck figure; where that is that nothing is claimed of it, the cell says so and why,
        and a line under the table says it whole.
    :return: The cell's text.
    """
    if instead is not None and luck is not None and luck.lead:
        return f"{luck.verdict()}; {instead}"
    held = not_judged(withheld)
    if verdict.outcome == "untested" or (_on_its_bet(family, comparison) and withheld != "constant"):
        return verdict.words
    if held is not None:
        return held.aside
    if luck is not None:
        return luck.verdict() + added
    return UNDECIDED_NO_LUCK + added if verdict.outcome == "not_separated" else verdict.words


def _called_cell(verdict: Verdict, comparison: FamilyComparison, *, instead: str | None = None) -> str:
    """What a contrast is called, both facts where it is shown worse and within the margin, and why where it is called
    nothing: for a lead beside the reading its question is decided on, that it is one, and that reading (``instead``), as the
    contrasts table says it."""
    shown_worse = verdict.outcome == "equivalent" and verdict.shown_worse
    called = SHOWN_WORSE_WITHIN.capitalize() if shown_worse else CALLED_WORDS.get(verdict.outcome, verdict.outcome)
    lead = instead is not None and verdict.outcome == "not_separated"
    why = f"{LEAD}; {instead}" if lead else written_reason(comparison.not_separated_reason)
    return f"{called}: {why}" if why else called


def _decided_when(comparison: FamilyComparison, forms: PageForms) -> str:
    """When a contrast the bet decided was decided, said after its decision (:func:`decided_words`); empty for any other
    contrast."""
    if comparison.decided_at_cases is None or comparison.decided_evidence is None:
        return ""
    evidence = comparison.decided_evidence
    figure = forms.multiple(min(evidence, _EVIDENCE_SHOWN_TO)).text
    return decided_words(comparison.decided_at_cases, f"over {figure}" if evidence > _EVIDENCE_SHOWN_TO else figure)


def _contrast_words(
    bundle: AnalysisContextBundle,
    comparison: FamilyComparison,
    arms: tuple[str, str],
    margin: float | None,
    heading: str,
    ruler: MeasureRuler,
    forms: PageForms,
    *,
    on_its_bet: bool = False,
    provable: bool = False,
    decided: bool = False,
    instead: str | None = None,
) -> str:
    """A tested contrast's verdict in words: the verdict naming the arm and the control (``arms``) by label, why where
    there is more to say, its margin, materiality. An undecided contrast is said by its luck where it holds one, in the
    words its row carries, the figure left to the evidence after it where its bet may still call it (``v2 ahead of v1,
    but that could be chance``). One the bet read that no luck speaks for says where the arm stands (``v2 ahead of v1,
    undecided``), never that the evidence leaves the arms undecided. A lead beside the reading its question is decided on
    says that reading (``instead``: ``v2 reads higher than v1, a lead; the question is decided on Right score``). A
    question's undecided primary (``provable``), which its bet can still decide, says besides that
    its proof is pending (``…; proof pending``). One a campaign is ``decided`` on that its margin's test shows inside
    says what every page of the campaign says of it (``v2 against v1 no worse than the margin``)."""
    luck = comparison_change(bundle, comparison) if comparison.verdict == "not_separated" else None
    if (alike := moved_alike(bundle, comparison, *arms)) is not None:
        return alike
    # Cases that disagree leave nothing pending.
    provable = provable and comparison.evidence_better is not None and comparison.held_back != "disagree"
    if luck is not None and luck.lead and instead is not None:
        return f"{luck.clause(*arms)}; {instead}"
    if luck is not None and luck.pending and not luck.undecided:
        said = luck.clause(
            *arms, figure=False, better_end=LOWER_IS_BETTER if comparison.higher_is_better is False else ""
        )
        said += PROOF_PENDING if provable else ""
    elif on_its_bet:
        said = standing_words(
            standing_side(comparison.delta, higher_is_better=comparison.higher_is_better),
            *arms,
            higher_is_better=comparison.higher_is_better,
            provable=provable,
        )
    elif luck is not None:
        # What a measure with no range leaves out is counted once, by the words added after it.
        said = luck.clause(*arms, why=not comparison.failed_left_out)
    elif decided and comparison.verdict == "equivalent":
        said = inside_clause(*arms, worse=False)
    else:
        said = comparison_words(comparison.verdict, *arms, higher_is_better=comparison.higher_is_better)
        said += f", {WITHIN_MARGIN}" if comparison.within_margin else ""
    by_luck = luck is not None and not on_its_bet
    return said + _added_words(comparison, margin, heading, ruler, forms, by_luck=by_luck)


def _added_words(
    comparison: FamilyComparison,
    margin: float | None,
    heading: str,
    ruler: MeasureRuler,
    forms: PageForms,
    *,
    by_luck: bool,
) -> str:
    """What a contrast's words add to its decision: when its bet decided it, why it was not tested or not decided, its
    margin, its materiality, and the trials it was decided without, as its measure declares no range.

    :param by_luck: Whether the decision is said by its luck: why it is called nothing is then said beside the call
        (:func:`_called_cell`), never of the change.
    """
    on_runs = ", declared on the runs" if comparison.margin_source == "run" else ""
    left_out = unread_trials_said(0, sum(comparison.unread_left_out or ()), comparison.failed_left_out)
    # Where failed trials are why no direction is claimed, the stored reason is what the trials left out say.
    undecided_why = None if by_luck or comparison.failed_left_out else reason_words(comparison.not_separated_reason)
    return (
        _decided_when(comparison, forms)
        + (f" ({reason_words(comparison.untested_reason)})" if comparison.untested_reason else "")
        + (f" ({undecided_why})" if undecided_why else "")
        + (
            f" (margin {_margin_text(margin, ruler, forms, comparison)}{on_runs})"
            if (comparison.verdict == "equivalent" or comparison.within_margin) and margin is not None
            else ""
        )
        + (
            _immaterial_words(margin, heading, ruler, forms, comparison)
            if comparison.materiality == "immaterial"
            and comparison.verdict != "equivalent"
            and not comparison.within_margin
            else ""
        )
        + (f" ({left_out})" if left_out else "")
    )


class _ContrastRows(NamedTuple):
    """The rows one set of families lays out in the contrasts table, and what the section says of them."""

    #: The rows of contrasts that can resolve, and their statistics, row for row.
    shown: list[dict[str, TableCell]]
    statistics: list[dict[str, TableCell]]
    #: The fewest usable cases of each contrast left out under the case floor.
    under: list[int]
    #: Whether a row brackets a claim reading's grounded share.
    bracketed: bool
    #: What heads the column of intervals: that they are likely ranges, with how many comparisons they are adjusted for,
    #: or what a change is called on where that is another interval than its likely range; and what heads the likely ranges.
    interval_head: str
    range_head: str
    #: Whether a row holds a luck figure: the table then says each change by it, and the interval it is called on sits
    #: with its p and the call, in the statistics.
    lucky: bool
    #: Whether a row holds a likely range, which the table then draws and gives a column.
    ranged: bool
    #: The rows whose luck is withheld, each by its reading and arm, by why (``Contrast.luck_withheld``): a line under
    #: the table says so, since no cell of it does.
    withheld: dict[str, list[str]]
    #: Why a row on the pass is said no more strongly, where trials whose pass is unknown are the reason: each reading's
    #: heading and the sentence.
    unknown: list[str]


def _contrast_table_rows(
    bundle: AnalysisContextBundle,
    surface: DecisionSurface,
    families: Sequence[ComparisonFamily],
    verdicts: Sequence[Verdict],
    charts: _ChartLedger,
    rulers: Rulers,
    forms: PageForms,
    *,
    exploratory: bool = False,
) -> _ContrastRows:
    """The contrasts table's rows over ``families``, each comparison beside its typed verdict, in order; an
    ``exploratory`` family's statistics name it so, where a question's say which question. A contrast against an arm
    that answered nothing is no row: nothing is compared with it (:func:`_nothing_compared_note`)."""
    typed = iter(verdicts)
    silent = answered_nothing(bundle)
    claimed = _claim_arms(bundle)
    bracketed = False
    shown: list[dict[str, TableCell]] = []
    statistics: list[dict[str, TableCell]] = []
    under: list[int] = []
    withheld: dict[str, list[str]] = {}
    unknown: list[str] = []
    lucks = [
        comparison_change(bundle, one)
        for family in families
        for one in family.comparisons
        if forms.small_n(one) is None and not {one.contrast.variant_key, one.control.variant_key} & silent
    ]
    lucky = any(luck is not None for luck in lucks)
    # Where one comparison laid out holds a likely range, every row's line is its own, so one with none draws no line:
    # two kinds of line in one table would read as one.
    ranged = any(luck is not None and luck.range is not None for luck in lucks)
    adjusted: list[int | None] = []
    read_by: list[int | None] = []
    # Whether some change is called on another interval than its likely range.
    apart = False
    for family in families:
        for comparison in family.comparisons:
            verdict = next(typed)
            if min(comparison.control.n_cases, comparison.contrast.n_cases) == 0:
                continue
            if {comparison.contrast.variant_key, comparison.control.variant_key} & silent:
                continue
            ruler = rulers.of(comparison.name, comparison.reading)
            if (small := forms.small_n(comparison)) is not None:
                under.append(small)
                continue
            heading = ruler.scaled(verdict.heading)
            places = forms.contrast_places(comparison.name, comparison.reading)
            # Where neither arm varied, an interval on their change says nothing, and the cell says so instead.
            unvaried = _no_variation(surface, comparison, ruler, forms, places)
            interval = unvaried or _interval_on_delta(
                comparison.interval,
                ruler,
                forms,
                places=places,
                measure=comparison.name,
                kind=comparison.reading,
            )
            luck = comparison_change(bundle, comparison)
            why = luck_withheld(bundle, comparison) if luck is None else None
            if why is not None:
                withheld.setdefault(why, []).append(f"{heading}, {verdict.arm}")
            if luck is not None and verdict.control is not None:
                if (held_open := luck.unknown_said(verdict.arm, verdict.control)) is not None:
                    unknown.append(f"{heading}: {held_open}.")
            margin = _contrast_margin(bundle, comparison)
            # A row draws how big the change could be by its luck, which holds zero wherever its words claim nothing;
            # one whose margin is drawn draws the one the margin is read on.
            likely = luck.range if luck is not None else None
            if comparison.interval is not None:
                adjusted.append(luck.adjusted if luck is not None else adjusted_over(family))
                apart |= likely is not None and likely != comparison.interval
            if luck is not None and likely is not None:
                read_by.append(luck.adjusted)
            on_margin = comparison.bounded_interval if family.bounded_level is not None else None
            drawn = (
                (on_margin or comparison.interval if margin is not None else likely) if ranged else comparison.interval
            )
            # The interval is drawn in the row only where both arms have the cases and one was computed.
            arm_ok = charts.drawable(
                comparison.contrast.variant_key,
                min(comparison.contrast.n_cases, comparison.control.n_cases),
                drawn if comparison.delta is not None else None,
                heading,
                # Why it draws none, as its own row says it.
                why=unvaried or (None if why is None else LUCK_WITHHELD[why].why),
            )
            control_ok = charts.drawable(
                comparison.control.variant_key, comparison.control.n_cases, (0.0, 0.0), heading
            )
            # A claim reading's arms, for the grounded share's bracket and the cells each side lost to claim grading.
            held_control, held_arm = (
                claimed.get((comparison.name, side.variant_key, side.apparatus_class_id))
                if comparison.reading == "judged"
                else None
                for side in (comparison.control, comparison.contrast)
            )
            bracketed |= any(
                held is not None and held.resolved_mean is not None and not side.n_left_out
                for held, side in ((held_control, comparison.control), (held_arm, comparison.contrast))
            )
            shown.append(
                {
                    "reading": TableCell(value=_with_scale(heading, places)),
                    "contrast": TableCell(value=verdict.arm),
                    "control_label": TableCell(value=verdict.control),
                    "control": _side_cell(surface, comparison, comparison.control, ruler, forms, places, held_control),
                    "arm": _side_cell(surface, comparison, comparison.contrast, ruler, forms, places, held_arm),
                    "change": forms.ruled_change_cell(
                        ruler,
                        comparison.delta,
                        interval=drawn if arm_ok and control_ok and unvaried is None else None,
                        margin=margin,
                        places=places.change if places is not None else None,
                        measure=comparison.name,
                        kind=comparison.reading,
                    ),
                    "interval": forms.of_measure(
                        TableCell(value=interval), measure=comparison.name, kind=comparison.reading
                    ),
                    "range": forms.of_measure(
                        TableCell(
                            value=unvaried
                            or _interval_on_delta(
                                likely,
                                ruler,
                                forms,
                                places=places,
                                measure=comparison.name,
                                kind=comparison.reading,
                            )
                        ),
                        measure=comparison.name,
                        kind=comparison.reading,
                    ),
                    "luck": TableCell(value=luck.figure if luck is not None else LUCK_UNKNOWN),
                    "verdict": TableCell(
                        value=_verdict_cell(
                            verdict,
                            comparison,
                            family,
                            luck,
                            _added_words(comparison, margin, verdict.heading, ruler, forms, by_luck=luck is not None),
                            withheld=why,
                            instead=decided_instead(bundle) if _beside_its_primary(family, comparison) else None,
                        )
                    ),
                    "cases": TableCell(
                        value=_comparison_cases(bundle, comparison) + _lost_text(held_control, held_arm)
                    ),
                }
            )
            statistics.append(
                {
                    "question": TableCell(
                        value="exploratory" if exploratory else "Q1" if family.aspect is not None else "campaign-wide"
                    ),
                    "reading": TableCell(value=heading),
                    "contrast": TableCell(value=verdict.arm),
                    "control_mean": forms.ruled_level_cell(
                        ruler, comparison.control.mean, places, measure=comparison.name, kind=comparison.reading
                    ),
                    "arm_mean": forms.ruled_level_cell(
                        ruler, comparison.contrast.mean, places, measure=comparison.name, kind=comparison.reading
                    ),
                    # Each statistic in its fixed form: an effect and a correlation at two decimals, p as APA writes it.
                    "hedges_g": _fixed_cell(forms.effect(comparison.hedges_g)),
                    "pairing_r": _fixed_cell(
                        forms.effect(
                            comparison.pairing_correlation.r if comparison.pairing_correlation is not None else None
                        )
                    ),
                    "p_adjusted": _fixed_cell(forms.p(comparison.p_adjusted)),
                    "interval": shown[-1]["interval"],
                    "called": TableCell(
                        value=_called_cell(
                            verdict,
                            comparison,
                            instead=decided_instead(bundle) if _beside_its_primary(family, comparison) else None,
                        )
                    ),
                }
            )
    if lucky:
        # A pair with no luck figure says so, and keeps what the engine's own test came to, with its range beside it,
        # since no column of this table holds that interval.
        for row in shown:
            if row["luck"].value == LUCK_UNKNOWN and row["interval"].value not in (None, row["range"].value):
                said = str(row["verdict"].value).replace(UNDECIDED_NO_LUCK, UNDECIDED, 1)
                row["verdict"] = TableCell(value=f"{said} ({row['interval'].value})")
    head = CALLED_INTERVAL if apart else likely_range_head(adjusted)
    return _ContrastRows(
        shown, statistics, under, bracketed, head, likely_range_head(read_by), lucky, ranged, withheld, unknown
    )


#: The mark of the line on the level each of an aspect's ranges is read at, which a campaign's page says once for every
#: aspect in its own methods.
RANGE_LEVEL_ANCHOR = "range-levels"


def _withheld_note(laid: _ContrastRows) -> list[ReportBlock]:
    """The lines under a contrasts table that say why some row, or every one, holds no luck figure where it is withheld;
    and which row on the pass is said no more strongly for the trials whose pass is unknown."""
    notes: list[ReportBlock] = [_note(said) for said in laid.unknown]
    for why, rows in laid.withheld.items():
        which = NO_LUCK_FOR_ANY if len(rows) == len(laid.shown) else "; ".join(rows)
        notes.append(_note(LUCK_WITHHELD[why].long.format(which=which)))
    return notes


def _comparison_blocks(
    bundle: AnalysisContextBundle,
    surface: DecisionSurface,
    verdicts: Sequence[Verdict],
    charts: _ChartLedger,
    arm: Callable[[str], str],
    rulers: Rulers,
    forms: PageForms,
    leads_read: Sequence[Verdict] = (),
) -> list[ReportBlock]:
    """The contrasts that can resolve, as one table of each arm's value beside the control's, with their statistics
    folded away.

    Each row is a reading: the control's figure with its interval, then the arm's, then the change with its interval
    drawn in the row (the ``change`` cell carries it, and HTML draws it as a glyph on one scale per unit), the
    interval as text, the verdict and the cases. Two arms, and each arm's figure heads its own column, so a row reads
    across; more, and each row is one reading on one arm, the control's figure repeated, since a column per arm and a
    change per arm would not stay legible at three or four.

    A contrast with a side under the case floor is never a row: when none can resolve, the section is one line, and
    otherwise one line counts the ones left out. A reading one side carries on no trial is no contrast at all, and the
    methods count it. The level the intervals hold at is said once, in the column's header, where every shown row
    holds at one level; where families differ, each cell says its own.

    The leads (``MultipleComparisons.exploratory``, typed in ``leads_read`` by :func:`contrast_verdicts`) follow in a
    table of their own, titled as exploratory, with their own level and their disclosure: they decide nothing.
    """
    comparisons = bundle.multiple_comparisons
    if not comparisons.families:
        if comparisons.withheld:
            return [DisclosureBlock(section="contrasts", source="comparisons", text=comparisons.withheld)]
        return []
    laid = _contrast_table_rows(bundle, surface, comparisons.families, verdicts, charts, rulers, forms)
    shown, under, bracketed = laid.shown, laid.under, laid.bracketed
    blocks: list[ReportBlock] = []
    # A withheld claim reading is in no family, so no row tests it: the section says it ranks nothing, and why.
    if withheld := [
        judged_heading(measure.name, measure.reader_name) for measure in bundle.judged_measures if measure.withheld
    ]:
        blocks.append(
            DisclosureBlock(
                section="contrasts",
                source="comparisons",
                text=(
                    f"Withheld: {_listed(withheld)}. "
                    + ("Its arms" if len(withheld) == 1 else "On each, the arms")
                    + " lost cells to claim grading at shares that differ beyond chance, so no arm's figure is read "
                    "as the arm's, and " + ("it ranks nothing." if len(withheld) == 1 else "none of them ranks.")
                ),
            )
        )
    if under and not shown:
        blocks.append(
            DisclosureBlock(
                section="contrasts",
                source="comparisons",
                text=(
                    f"No contrast can resolve: a side has {min(under)} usable case{'' if min(under) == 1 else 's'}; "
                    f"a difference is tested only from {MIN_CASES} independent cases."
                ),
                term="case floor",
            )
        )
    elif under:
        blocks.append(
            DisclosureBlock(
                section="contrasts",
                source="comparisons",
                text=f"{len(under)} more contrasts are not shown: a side has under {MIN_CASES} usable cases.",
                term="case floor",
            )
        )
    if shown:
        blocks += _contrasts_tables(bundle, comparisons.families, laid, arm, forms)
        blocks += [
            DisclosureBlock(section="contrasts", source="comparisons", text=line)
            for line in _claim_share_plans(bundle, verdicts, forms)
        ]
        blocks += _withheld_note(laid)
        if laid.lucky:
            blocks.append(_note(CALLED_LEAD if decided_family(bundle) is None else CALLED_LEAD_DECIDED))
            if any(
                _contrast_margin(bundle, one) is not None
                for family in comparisons.families
                for one in family.comparisons
            ):
                blocks.append(_note(MARGIN_DRAWN))
            blocks += [_note(line) for line in _margin_test_lines(bundle, verdicts, rulers, forms)]
    blocks += _nothing_compared_note(bundle, arm)
    blocks.extend(_note(_disclosed(bundle, surface, family)) for family in comparisons.families)
    # The decision's plan sentence follows its own table's notes, before the leads' table and theirs.
    if shown:
        blocks.extend(_note(line) for line in _plan_lines(bundle, surface, forms, comparisons.families))
    if comparisons.exploratory is not None:
        leads = _contrast_table_rows(
            bundle, surface, [comparisons.exploratory], leads_read, charts, rulers, forms, exploratory=True
        )
        bracketed |= leads.bracketed
        if leads.shown:
            blocks += _contrasts_tables(bundle, [comparisons.exploratory], leads, arm, forms, exploratory=True)
            blocks += _withheld_note(leads)
            looks = bundle.reading_scope.looks
            if looks is not None and looks.planned is not None:
                # No lead is called, so what an unkept plan leaves unshown is each one's own interval. With no plan each is
                # read at one look's level, and pays for no other.
                plan = _plan_lines(bundle, surface, forms, [comparisons.exploratory], held=LEADS_HELD)
                blocks.extend(_note(line) for line in plan)
        if leads.under:
            blocks.append(
                DisclosureBlock(
                    section="contrasts",
                    source="comparisons",
                    text=(
                        f"{len(leads.under)} exploratory contrast{'s are' if len(leads.under) != 1 else ' is'} not "
                        f"shown: a side has under {MIN_CASES} usable cases."
                    ),
                    term="case floor",
                )
            )
        blocks.append(_note(_disclosed(bundle, surface, comparisons.exploratory)))
    if levels := range_levels(ranges_read(bundle, forms=forms)):
        blocks.append(_note(levels).model_copy(update={"anchor": RANGE_LEVEL_ANCHOR}))
    if bracketed:
        blocks.append(_note(BRACKET_NOTE))
    unranged = sorted(
        {
            reading_heading(
                surface,
                comparison.name,
                comparison.reading,
                declared=bundle.reading_label(comparison.name, comparison.reading),
            )
            for family in comparisons.stated_families()
            for comparison in family.comparisons
            if comparison.equivalence_untested_reason is not None
        }
    )
    if unranged:
        blocks.append(_note(f"Equivalence untested on {_listed(unranged)}: {EQUIVALENCE_NEEDS_RANGE}."))
    if bundle.run_margins_withheld is not None:
        blocks.append(_note(bundle.run_margins_withheld))
    blocks += [_note(text) for text in bundle.launch_declarations]
    return blocks


def claim_share_plans(
    bundle: AnalysisContextBundle, *, forms: PageForms | None = None, arm_labels: Mapping[str, str] | None = None
) -> list[str]:
    """About how many cases would decide each undecided claim share reading in four runs of five, one sentence per arm,
    as its page and the quick print say it: ``Planning estimate for v2 against v1: if new cases come out like these,
    about 26 cases in all would decide Share of answers with a false claim (answer.claims, judged) four times in
    five.``

    A claim share moves only on the cases that hold a claim to count, so a handful of cases often leaves one undecided
    where the arms look apart, and "undecided" alone reads as "no difference" (#1304). Said only where more cases could
    decide the reading as it stands (:func:`_cases_to_decide`), and never over a run that did not finish, whose next
    step is to finish it.

    :param bundle: The aspect's evidence.
    :param forms: The aspect page's forms; None builds the bundle's own.
    :param arm_labels: The names a surface prints the arms by, by variant key; None names each arm by its variant.
    :return: The sentences, empty where no undecided share has an estimate.
    """
    page = forms if forms is not None else PageForms.of_bundle(bundle)
    verdicts = contrast_verdicts(bundle, bundle_decision_surface(bundle), arm_labels=arm_labels, forms=page)
    return _claim_share_plans(bundle, verdicts, page)


def _claim_share_plans(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], forms: PageForms) -> list[str]:
    """:func:`claim_share_plans` over the contrasts' typed verdicts, in their row order."""
    if bundle_stopped_short(bundle) is not None:
        return []
    shares = {
        measure.name
        for measure in bundle.judged_measures
        if measure.instrument is not None
        and measure.withheld is None
        and claim_reading_is_share(measure.name, measure.instrument)
    }
    typed = iter(verdicts)
    looks = bundle.reading_scope.looks
    planned: dict[tuple[str, str, bool, SizedFor | None], dict[tuple[int, bool], list[str]]] = {}
    for family in bundle.multiple_comparisons.families:
        for comparison in family.comparisons:
            verdict = next(typed)
            if comparison.reading != "judged" or comparison.name not in shares or verdict.control is None:
                continue
            if (needed := _cases_to_decide(family, comparison, looks)) is not None:
                cases, beyond, sized_for = needed
                arms = (verdict.arm, verdict.control, comparison.test == "paired", sized_for)
                planned.setdefault(arms, {}).setdefault((cases, beyond), []).append(verdict.heading)
    return [
        cases_to_decide_sentence(
            arm,
            control,
            [
                (forms.count_alone(cases).text, beyond, listed(readings))
                for (cases, beyond), readings in sorted(by_cases.items())
            ],
            paired=paired,
            sized_for=sized_for,
        )
        for (arm, control, paired, sized_for), by_cases in planned.items()
    ]


def _cases_to_decide(
    family: ComparisonFamily, comparison: FamilyComparison, looks: Looks | None
) -> tuple[int, bool, SizedFor | None] | None:
    """About how many cases would decide an undecided share on 0 to 1 four times in five
    (:data:`~threetears.evals.analysis.separation.POWER`), by the test that reads it, if new cases come out like the ones
    run: a size to plan by. A reading the running bet decides is these cases carried on until it does, at the level its
    family reads it at (:func:`_cases_to_carry_on`). A campaign's is read again by the bounded test at its next look, or,
    where its plan is spent, at a new campaign's one (:func:`~threetears.evals.analysis.separation.rerun_read`), and is
    sized as every reading the engine tests is
    (:func:`~threetears.evals.analysis.separation.reading_cases_to_settle`). Always more than ran, but in a new campaign,
    with whether even that many would not: the count then is the most a plan reads
    (:data:`~threetears.evals.analysis.stats.UNPAIRED_PROJECTION_CAP`, or four times the cases run); and with which look
    it is for, None for a bet read after every case.

    None where no number of cases would decide it as it stands: a reading already decided or not tested, arms that read
    alike, a lead, or a secondary reading of a question decided on its primary, neither of which decides anything. None too where every
    case differs by the same amount, since nothing then says how far new ones will vary.
    """
    values, delta = comparison.case_values, comparison.delta
    if (
        comparison.verdict != "not_separated"
        or family.primary is not None
        or not family.family_size
        or not delta
        or values is None
        or PageForms.small_n(comparison) is not None
    ):
        return None
    control, contrast = values
    ran, paired = min(len(control), len(contrast)), comparison.test == "paired"
    most = max(UNPAIRED_PROJECTION_CAP, 4 * ran)
    sized_for: SizedFor | None = None
    if comparison.evidence_better is not None:
        level = comparison.interval_level if comparison.interval_level is not None else family.interval_level
        if level is None:
            return None
        needed = _cases_to_carry_on(tuple(control), tuple(contrast), 1.0 - level, most)
    else:
        planned, taken = (None, None) if looks is None else (looks.planned, looks.taken)
        level, new = rerun_read(planned, taken, family.family_size)
        sized_for = "new_campaign" if new else "next_look"
        try:
            needed = reading_cases_to_settle(
                case_spread(values, None) if paired else None,
                100 * delta,
                0.0,
                level,
                sided=2,
                power=POWER,
                rate=100 * math.fsum(control) / len(control),
            )
        except PastAnyPlan:
            needed = most + 1
        except NoSpread:
            # NOSILENT: every case differs alike, which is no fault: no share of runs can be promised, so none is said.
            return None
    if needed > most:
        return most, True, sized_for
    return needed if sized_for == "new_campaign" else max(needed, ran + 1), False, sized_for


#: The seeded runs :func:`_cases_to_carry_on` carries on: enough to read four in five to about three points.
_RUNS_CARRIED_ON = 200


@functools.lru_cache(maxsize=256)
def _cases_to_carry_on(control: tuple[float, ...], contrast: tuple[float, ...], alpha: float, most: int) -> int:
    """The cases in all by which the running bet has decided in four runs of five, each these paired cases carried on
    with new ones drawn from them, seeded, and read by the bet itself
    (:func:`~threetears.evals.analysis.stats.bet_decided_at`); ``most + 1`` where fewer had by ``most``.

    The bet is read after every case, so a decision made on the way stands. Its cases merely repeated in order would
    say where one run with no luck in it decides, which is about an even chance for a real one.
    """
    ran = len(control)

    def decided(cases: Sequence[int]) -> int | None:
        held = bet_decided_at(
            [control[case] for case in cases], [contrast[case] for case in cases], value_range=(0.0, 1.0), alpha=alpha
        )
        return None if held is None else held[0]

    # With no luck in it a run decides by here: past the most, no need to draw one.
    even = decided([case % ran for case in range(most)])
    if even is None:
        return most + 1
    draws = [SeededDraw(f"carried-on-{run}") for run in range(_RUNS_CARRIED_ON)]
    runs = [list(range(ran)) for _ in draws]
    asked, reach = math.ceil(POWER * len(runs)), even
    while True:
        reach = min(2 * reach, most)
        for draw, cases in zip(draws, runs):
            cases.extend(draw.below(ran) for _ in range(reach - len(cases)))
        found = sorted(at for cases in runs if (at := decided(cases)) is not None)
        if len(found) >= asked:
            return found[asked - 1]
        if reach >= most:
            return most + 1


def _nothing_compared_note(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> list[ReportBlock]:
    """The line under the contrasts saying which arms no row compares, because each answered nothing
    (:func:`~threetears.evals.analysis.report.verdict.answered_nothing`): ``Nothing is compared with b: it failed on
    every case without answering, so no answer of its was graded.``; none where no contrast was left out so."""
    nothing = answered_nothing(bundle)
    compared = {
        key
        for family in bundle.multiple_comparisons.families
        for comparison in family.comparisons
        for key in (comparison.contrast.variant_key, comparison.control.variant_key)
    }
    silent = [board.variant_key for board in bundle.scoreboard if board.variant_key in nothing & compared]
    if not silent:
        return []
    one = len(silent) == 1
    said = (
        "it failed on every case without answering, so no answer of its was graded"
        if one
        else "each failed on every case without answering, so no answer of theirs was graded"
    )
    return [
        DisclosureBlock(
            section="contrasts",
            source="comparisons",
            text=f"Nothing is compared with {_listed([arm(key) for key in silent])}: {said}.",
        )
    ]


def _interval_column(laid: _ContrastRows) -> TableColumn:
    named = "interval" if laid.interval_head == CALLED_INTERVAL else "likely range"
    return TableColumn(key="interval", header=laid.interval_head, term=named)


def _contrasts_tables(
    bundle: AnalysisContextBundle,
    families: Sequence[ComparisonFamily],
    laid: _ContrastRows,
    arm: Callable[[str], str],
    forms: PageForms,
    *,
    exploratory: bool = False,
) -> list[ReportBlock]:
    """The contrasts table over ``laid``'s rows and its statistics folded beneath it; ``exploratory`` titles them as
    an aspect's leads, under names of their own. A lead read by its luck says one range, its row's: the fold gives no
    second."""
    shown, statistics = laid.shown, laid.statistics
    control = _control_key(bundle)
    candidates = list(dict.fromkeys(str(row["contrast"].value) for row in shown))
    controls = list(dict.fromkeys(str(row["control_label"].value) for row in shown))
    # Two arms: each arm's figure heads its own column, and an arm column would only repeat the header.
    two_arms = len(candidates) == 1 and len(controls) == 1
    columns = [
        TableColumn(key="reading", header="Reading", term="reading"),
        *([] if two_arms else [TableColumn(key="contrast", header="Arm")]),
        TableColumn(key="control", header=f"▸ {controls[0]}" if len(controls) == 1 else "Control", term="control"),
        TableColumn(key="arm", header=candidates[0] if two_arms else "Value", term="arm mean"),
        TableColumn(key="change", header="Change", term="change"),
        *(
            [
                TableColumn(key="luck", header=LUCK_HEADER, term="luck"),
                TableColumn(key="verdict", header=SO_HEADER, term="verdict"),
                *([TableColumn(key="range", header=laid.range_head, term="likely range")] if laid.ranged else []),
            ]
            if laid.lucky
            else [
                _interval_column(laid),
                TableColumn(key="verdict", header="Verdict", term="verdict"),
            ]
        ),
        TableColumn(key="cases", header="Cases", term="cases"),
    ]
    called = [
        *([_interval_column(laid)] if laid.lucky and not exploratory else []),
        # Why no test could read a change, and what would let one, is said here alone.
        *([TableColumn(key="called", header=CALLED_HEADER)] if laid.lucky or "constant" in laid.withheld else []),
    ]
    held = {column.key for column in called}
    titled = "Calls and statistics" if laid.lucky and not exploratory else "Statistics"
    against = f"against {arm(control)}" if control is not None else "against the control"
    return [
        TableBlock(
            section="contrasts",
            name="exploratory_comparisons" if exploratory else "comparisons",
            title=f"Exploratory readings {against}" if exploratory else against[:1].upper() + against[1:],
            columns=columns,
            rows=[{column.key: row[column.key] for column in columns} for row in shown],
            order=(
                "as the bundle tested them, apart from the decision"
                if exploratory
                else "by declared question, then as the bundle tested them"
            )
            + ("" if two_arms else "; one row per reading on each arm, the control's figure repeated"),
            total_rows=len(shown),
            key_columns=1 if two_arms else 2,
        ),
        TableBlock(
            section="contrasts",
            name="exploratory_comparison_statistics" if exploratory else "comparison_statistics",
            title=f"Exploratory: {titled[:1].lower()}{titled[1:]}" if exploratory else titled,
            columns=[
                TableColumn(key="question", header="Question"),
                TableColumn(key="reading", header="Reading", term="reading"),
                TableColumn(key="contrast", header="Arm"),
                TableColumn(key="control_mean", header="Control mean", term="control mean"),
                TableColumn(key="arm_mean", header="Arm mean", term="arm mean"),
                *called,
                TableColumn(key="hedges_g", header="Hedges' g", term="Hedges' g"),
                TableColumn(key="pairing_r", header="Pairing r", term="pairing r"),
                TableColumn(key="p_adjusted", header="Adjusted p", term="adjusted p"),
            ],
            rows=[
                {key: cell for key, cell in row.items() if key in held or key not in ("interval", "called")}
                for row in statistics
            ],
            order="row for row as the contrasts above",
            total_rows=len(statistics),
            details=True,
        ),
    ]


def contrast_rows(
    bundle: AnalysisContextBundle,
    *,
    forms: PageForms | None = None,
    arm_labels: Mapping[str, str] | None = None,
) -> list[dict[str, CellValue]]:
    """Every contrast the bundle's deciding families tested against the control, one row each, in
    :func:`contrast_verdicts`' order: never a lead (``MultipleComparisons.exploratory``).

    The page shows only the contrasts that can resolve; a program reads them all here. A contrast with a side under
    the case floor states no change, interval, effect size or p: on so few cases a rate states none. Nor does one the
    bundle states no change for, as against an arm that answered nothing, whose own mean is None too, as is the row's
    advice: nothing was compared with it, and its ``verdict`` says why. Every figure
    is the page's, on the reading's one ruler for the report, and ``unit`` names it: a share in percent (its change
    and interval in points), a cost on the scale its ``reading`` names, a time in the unit the page states it in. A
    program that wants the measure's own units reads :attr:`Report.verdicts` or the bundle, never these rows.

    :param bundle: The campaign's evidence.
    :param forms: The aspect page's forms, over its campaign's set of each measure
        (:meth:`~threetears.evals.analysis.report.forms.PageForms.of_aspects`), so every row reads as the page does;
        None for an aspect that is its own campaign (its bundle's forms alone).
    :param arm_labels: The names the page prints the arms by, by variant key, which replace their variants' names, as
        :func:`aspect_verdict` reads them; None names each arm by its variant.
    :return: One row per contrast, keyed ``question`` (in the words it was asked, or ``(campaign-wide)``), ``reading``,
        ``unit`` (the unit ``control_mean``, ``arm_mean`` and ``delta`` are in; a percent's delta is in points),
        ``contrast`` and ``control`` (each arm as the page names it), ``control_mean``, ``arm_mean``, ``delta`` and
        ``change`` (the delta with its interval, in words), ``interval`` (with the level it holds at), ``hedges_g``,
        ``pairing_r``, ``p_adjusted``, ``verdict`` (in words), ``cases`` and ``advice`` (``switch`` or ``keep`` on the
        reading the advice line reads, beside the proof ``verdict``; None on any other, and where no bet read it).
    """
    surface = bundle_decision_surface(bundle)
    # A program's rows read as the aspect's page does, its forms built once for every row.
    if forms is None:
        forms = PageForms.of_bundle(bundle)
    verdicts = iter(contrast_verdicts(bundle, surface, arm_labels=arm_labels, forms=forms))
    rulers = bundle_rulers(bundle)
    rows: list[dict[str, CellValue]] = []
    for family in bundle.multiple_comparisons.families:
        for comparison in family.comparisons:
            verdict = next(verdicts)
            ruler = rulers.of(comparison.name, comparison.reading)
            # A contrast with no change states no figure of a test, as one under the case floor states none: nothing
            # was compared (against an arm that answered nothing, say), and its verdict says why.
            untold = comparison.delta is None or forms.small_n(comparison) is not None
            places = forms.contrast_places(comparison.name, comparison.reading)
            # A program's row has no header to carry the interval's level, so the cell says it; where neither arm
            # varied, it says so, as the page's row does. A contrast under the case floor states neither.
            level = comparison.interval_level or family.interval_level
            interval = (
                None
                if untold
                else _no_variation(surface, comparison, ruler, forms, places)
                or _interval_on_delta(
                    comparison.interval,
                    ruler,
                    forms,
                    level,
                    places=places,
                    measure=comparison.name,
                    kind=comparison.reading,
                )
            )
            rows.append(
                {
                    "question": (
                        bundle.declared.question
                        if family.aspect is not None and bundle.declared is not None
                        else "(campaign-wide)"
                    ),
                    "reading": ruler.scaled(verdict.heading),
                    "unit": ruler.unit,
                    "contrast": verdict.arm,
                    "control": verdict.control,
                    "control_mean": _on_ruler(comparison.control.mean, ruler),
                    "arm_mean": _on_ruler(comparison.contrast.mean, ruler),
                    "delta": None if untold else _on_ruler(comparison.delta, ruler),
                    "change": None
                    if untold or comparison.delta is None
                    else forms.ruled_change_cell(
                        ruler,
                        comparison.delta,
                        places=places.change if places is not None else None,
                        measure=comparison.name,
                        kind=comparison.reading,
                    ).text
                    # The interval beside the change it is on, in its one form, in parentheses as an arm's is.
                    + (f" ({interval})" if interval else ""),
                    "interval": interval,
                    "hedges_g": None if untold else comparison.hedges_g,
                    "pairing_r": comparison.pairing_correlation.r
                    if comparison.pairing_correlation is not None and not untold
                    else None,
                    "p_adjusted": None if untold else comparison.p_adjusted,
                    "verdict": verdict.words,
                    "cases": _comparison_cases(bundle, comparison),
                    "advice": comparison.advice,
                }
            )
    return rows


def _fixed_cell(printed: Printed) -> TableCell:
    """A figure that is no measurement as a table's cell: its number, which a program sorts by, printed as decided."""
    if printed.value is None:
        return TableCell(value=None)
    return TableCell(value=printed.value, value_text=printed.text)


def _on_ruler(value: float | None, ruler: MeasureRuler) -> float | None:
    """A figure restated onto its measure's ruler, as a number, for a program; None for none."""
    return None if value is None else value * ruler.factor


def report_cell_labels(bundle: AnalysisContextBundle, *, arm_labels: Mapping[str, str] | None = None) -> dict[str, str]:
    """Each cell's arm as the page names it, by cell reference: its label, with its test setup where it ran under two.

    :param bundle: The campaign's evidence.
    :param arm_labels: The names the page prints the arms by, by variant key, which replace their variants' names, as
        :func:`aspect_verdict` reads them; None names each arm by its variant.
    :return: ``cell_ref -> name`` for every cell on the bundle's surface.
    """
    surface = bundle_decision_surface(bundle)
    name = _cell_namer(surface, _arm_names(bundle, labels=arm_labels))
    return {
        cell_ref(cell.variant_key, cell.apparatus_class_id): name(cell.variant_key, cell.apparatus_class_id)
        for cell in surface.cells
    }


__all__ = [
    "accepted_drop",
    "aspect_verdict",
    "claim_share_plans",
    "contrast_advice",
    "contrast_evidence",
    "contrast_lead",
    "contrast_standing",
    "ContrastStanding",
    "contrast_rows",
    "contrast_verdicts",
    "report_cell_labels",
]
