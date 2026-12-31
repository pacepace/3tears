"""The caveats code assigns on a report input, as the page reads them: thin reads of the one caveat list
(:mod:`~threetears.evals.analysis.caveats`), each read off the input as it stands with the words the page says it in.

What code decides (the options that survive, which one dominates, the modes a report may take) is the numbers side's
(:mod:`~threetears.evals.analysis.answer`), and every name of it is read here from there for the pages that import it
from this module.

A report states its confidence against the caveats :func:`report_caveats` lists, and never mentions a caveat
:func:`caveat_materiality` proved immaterial; code renders that one's checked line. The report document's invariants
and the editor's facts
(:mod:`~threetears.evals.analysis.report.doc_page.facts`) read the same decisions.

**Caveat ids.** Every entry of the report input's ``caveats`` gets one stable id, the same vocabulary the plan's flag,
confidence clauses and landing lists use:

========================================  ==========================================================================
``late:<criterion>``                      a criterion set after the results, unnamed (``late:aspect``,
                                          ``late:control``, ``late:margin``)
``late:<criterion>:<name>``               a named one (``late:floor:<floor key>``, ``late:bar:<measure>``,
                                          ``late:guardrail:<dimension>``)
``judge_uncalibrated``                    every judged dimension's tier and calibration are undetermined or
                                          insufficient
``confound:<id>``                         a confound, by its key in ``caveats.confounds``
``apparatus:<dimension>``                 an apparatus confound; a confound of the same dimension is this caveat
``short_run:<run id>``                    a run short of usable measurements
``unsettled:<aspect>``                    a surviving candidate's reading on an aspect declaring a margin is left
                                          unsettled past it (:func:`unsettled_arms`)
``latency``                               latency is not compared
``unreported:<observation>``              an observation recorded but not reported
========================================  ==========================================================================

**Implied caveats** (:func:`implied_caveats`). The ids above are the caveats the input states as caveats, the ones a
plan's flag and confidence clauses are checked against. What the input holds implies more, and an analyst's report
rests on these too; each is raised from what the input holds, never from what kind of eval it is, with one stable id
and the condition under which it matters (``matters_if``). They are not plan caveat ids: a stored plan never names
one.

========================================  ==========================================================================
``judge_unstated``                        a judged dimension whose judge the input does not describe: no model, no
                                          evidence tier, no calibration state
``judge_partly_uncalibrated``             some judged dimensions' judges are stated uncalibrated (tier and
                                          calibration undetermined or insufficient) while ``judge_uncalibrated``,
                                          which needs every one so, is not raised
``no_control``                            more than one arm and none is the control: no reading or contrast is paired
                                          against a baseline
``nothing_declared``                      no gate, guardrail or floor criterion, no margin, no floor read and no aspect
                                          a question asks of a control (one with no margin declares shown better
                                          than the control as good enough): nothing says what is good enough, so code
                                          ranks options on cost alone (a bar only warns)
``pass_check_unread:<aspect>``            a check the aspect declares its pass is made of was read on a smaller
                                          share of one arm's trials than of another's
``point_estimate:<criterion>``            a gate or guardrail a surviving option clears only on a point estimate:
                                          the figure it reads holds no interval there, stated or derived from its
                                          cells (:mod:`~threetears.evals.analysis.cell_mean`; a percentile never
                                          holds one)
``borderline:<criterion>``                a gate or guardrail a surviving option clears on its point estimate while
                                          the figure's interval reaches the wrong side of the line (the gate check's
                                          borderline, which counts as passing)
``best_of_n``                             a pick among three candidates or more: the best of many reads
                                          high by chance
========================================  ==========================================================================

**Scope and immateriality** are the list's: each entry's reach (:mod:`~threetears.evals.analysis.caveats`) and
whether code proved a late criterion immaterial (:func:`~threetears.evals.analysis.answer.late_immaterial`). Here a
caveat proved immaterial gets the one checked line code renders for it.

**What a caveat touches** (:func:`caveat_touches`): the arms and the measures a caveat could move, read off the input,
so a page ranks its caveats by whether each bears on what decides the call and never by a list of names. A setting that
moved on its own is what an arm's comparison tests, never something tangled with it, so a confound on a setting touches
only the arms that differ from the arm they are read against (the control, else the reference) in another setting too.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from threetears.evals.analysis.answer import (
    AskedStanding,
    DecisionAt,
    StandingWord,
    asked_standing,
    control_arm,
    decision_at,
    dominant_options,
    floors_not_held,
    separating_contrasts,
    shown_better,
    surviving_options,
    unsettled_arms,
    weighed_axes,
)
from threetears.evals.analysis.caveats import (
    cleared_borderline,
    from_legacy,
    implied,
    cleared_on_point_estimate,
    late_id,
    late_subject,
    uncalibrated_judges,
    unstated_judges,
)
from threetears.evals.analysis.bundle.schema import (
    REASONING_SHARE_DIVERGENCE,
    TRIAL_PASS_NAME,
    observed_mechanism_key,
)
from threetears.evals.analysis.report.level_words import level_of
from threetears.evals.analysis.report_input import Arm, CaveatEntry, ReportInput
from threetears.evals.kernel.covariates import REASONING_RATIO_KEY
from threetears.evals.schema.reading_states import CaveatReach

__all__ = [
    "AskedStanding",
    "Caveat",
    "CaveatReach",
    "CaveatTouch",
    "DecisionAt",
    "ImpliedCaveat",
    "Materiality",
    "StandingWord",
    "asked_standing",
    "caveat_materiality",
    "caveat_touches",
    "control_arm",
    "decision_at",
    "dominant_options",
    "every_caveat",
    "floors_not_held",
    "implied_caveats",
    "late_subject",
    "report_caveats",
    "separating_contrasts",
    "shown_better",
    "surviving_options",
    "unsettled_arms",
    "weighed_axes",
]

#: The checked line code renders for a late criterion it proved immaterial, by the criterion's kind.
_CHECKED = {
    "margin": "The late margin was checked: the call holds at every margin.",
    "floor": "The late floor was checked: the call holds at every margin the floor could take.",
    "bar": "The late bar was checked: a bar only warns, so the call holds at any bar.",
}

#: When each implied caveat matters, in one sentence: the condition a report's ``material_if`` weighs, by kind.
_MATTERS_IF = {
    "judge_unstated": (
        "it matters where a call rests on a judged figure: nothing says whose scores they are or how far they can be "
        "trusted, so a judge that is lenient or harsh on one arm moves the call"
    ),
    "judge_partly_uncalibrated": (
        "it matters where a call rests on one of these dimensions: no human ratings stand behind their judge"
    ),
    "no_control": (
        "it matters for any claim that one arm beats another: with no control nothing is read paired, so two arms "
        "compare only by their own figures and intervals"
    ),
    "nothing_declared": (
        "it matters for any call: with no gate, floor or margin declared, nothing says what is good enough, so "
        "code's dominance ranks options on cost alone and the trade is the owner's to price"
    ),
    "pass_check_unread": (
        "it matters where a call rests on the aspect's pass rates: a trial missing the check is left out unless "
        "another check failed it, so an arm read on it less often keeps its failures and loses trials that may have passed"
    ),
    "point_estimate": (
        "it matters where a surviving option clears the line by little: no interval says whether the clearance is "
        "more than noise, so a clearance inside its noise reads as a pass"
    ),
    "borderline": (
        "it matters where the call rests on an option clearing this line: its figure clears it, but the interval "
        "reaches past it, so the evidence allows a true figure on the wrong side and a re-run of the same size can "
        "read short of the line"
    ),
    "best_of_n": (
        "it matters where the pick leads the next option, or clears a line, by little: the best of many candidates "
        "reads high by chance, the more so the more there are, so a re-run on fresh cases tends to read it lower"
    ),
}


@dataclass(frozen=True)
class Caveat:
    """One entry of the report input's ``caveats``, by the id the plan names it by, and where it may land.

    :ivar id: The caveat's id (this module's id table).
    :ivar kind: The id's kind: ``late``, ``judge_uncalibrated``, ``confound``, ``apparatus``, ``short_run``,
        ``unsettled``, ``latency`` or ``unreported``.
    :ivar reach: ``report`` (the confidence is conditional on it), ``scoped`` (said beside a claim) or ``method``.
    """

    id: str
    kind: str
    reach: CaveatReach


@dataclass(frozen=True)
class Materiality:
    """Whether code proved a caveat immaterial.

    :ivar id: The caveat's id.
    :ivar immaterial: True when the decision holds across the caveat's whole plausible range.
    :ivar checked: The one line code renders for an immaterial caveat; None for an open one.
    """

    id: str
    immaterial: bool
    checked: str | None


@dataclass(frozen=True)
class ImpliedCaveat:
    """One caveat what the input holds implies (this module's Implied caveats), and what it touches.

    :ivar id: Its stable id.
    :ivar kind: The id's kind: ``judge_unstated``, ``judge_partly_uncalibrated``, ``no_control``,
        ``nothing_declared``, ``pass_check_unread``, ``point_estimate``, ``borderline`` or ``best_of_n``.
    :ivar reach: ``report`` (a call may rest on it) or ``scoped`` (said beside the claims it touches).
    :ivar matters_if: When it matters, in one sentence: the condition a report's ``material_if`` weighs.
    :ivar arms: The arms it touches, in the input's order; empty for every arm.
    :ivar measures: The measures and judged dimensions it touches, by key.
    :ivar at: For a point estimate: each surviving arm's figure that clears with no interval, as ``(arm, task, cell)``
        (the task or cell id where the criterion reads one there, else None).
    """

    id: str
    kind: str
    reach: CaveatReach
    matters_if: str
    arms: tuple[str, ...] = ()
    measures: tuple[str, ...] = ()
    at: tuple[tuple[str, str | None, str | None], ...] = ()


def report_caveats(report_input: ReportInput) -> list[Caveat]:
    """Every caveat the report input states, each once, by id, with where it may land: the list's stated
    raiser (:func:`~threetears.evals.analysis.caveats.from_legacy`), read off the input as it stands, so a copy of an
    input with a part changed reads its own.

    :param report_input: The report input.
    :return: Late criteria, the judge, confounds, apparatus confounds, short runs, unsettled aspects, latency, then
        unreported observations, each in the input's order; a confound that is only the change its comparisons test
        is none (:func:`_under_test`).
    """
    stated = [Caveat(entry.id, entry.kind, entry.reach) for entry in from_legacy(report_input)]
    return [caveat for caveat in stated if not _under_test(report_input, caveat)]


def _implied(report_input: ReportInput, entry: CaveatEntry) -> ImpliedCaveat:
    """One implied entry of the list as the page reads it: its sentence, and what it touches."""
    measures: tuple[str, ...] = ()
    at: tuple[tuple[str, str | None, str | None], ...] = ()
    if entry.kind == "judge_unstated":
        measures = unstated_judges(report_input)
    elif entry.kind == "judge_partly_uncalibrated":
        measures = uncalibrated_judges(report_input)
    else:
        for criterion in report_input.criteria:
            if entry.id == f"point_estimate:{criterion.id}":
                measures, at = (criterion.measure,), cleared_on_point_estimate(report_input, criterion.id)
            elif entry.id == f"borderline:{criterion.id}":
                measures, at = (criterion.measure,), cleared_borderline(report_input, criterion.id)
    return ImpliedCaveat(
        entry.id, entry.kind, entry.reach, _MATTERS_IF[entry.kind], tuple(entry.arms), measures=measures, at=at
    )


def implied_caveats(report_input: ReportInput) -> list[ImpliedCaveat]:
    """The caveats what the report input holds implies, beyond the ones it states: the list's
    implied raiser (:func:`~threetears.evals.analysis.caveats.implied`), read off the input as it stands.

    :param report_input: The report input.
    :return: The judge's, then no control, nothing declared, each aspect whose arms were not read on the same checks of
        its declared pass, each gate cleared on a point estimate, each gate cleared
        on a borderline figure, then a pick among many; each once, in that order.
    """
    return [_implied(report_input, entry) for entry in implied(report_input, from_legacy(report_input))]


def every_caveat(report_input: ReportInput) -> list[Caveat | ImpliedCaveat]:
    """Every caveat code assigns on a report input: the ones it states, then the ones what it holds implies.

    The one set a caveat id is known by: the analyst's ``caveats_list`` pages it, and a report document's validity
    (:func:`~threetears.evals.kernel.report_doc.report_doc_validity`) reads its ids, so the two cannot disagree.

    :param report_input: The report input.
    :return: :func:`report_caveats`, then :func:`implied_caveats`, each in its own order.
    """
    return [*report_caveats(report_input), *implied_caveats(report_input)]


def _lates(report_input: ReportInput) -> Iterator[tuple[str, str]]:
    for late in report_input.caveats.late_criteria:
        yield late_id(late), late.criterion


def caveat_materiality(report_input: ReportInput) -> dict[str, Materiality]:
    """For every stated caveat, whether code proved it immaterial, with the checked line it renders: the list's
    ``immaterial``, worded.

    :param report_input: The report input.
    :return: Each caveat's materiality, by id, in :func:`report_caveats`' order.
    """
    kinds = dict(_lates(report_input))
    found: dict[str, Materiality] = {}
    for entry in from_legacy(report_input):
        if entry.immaterial is True and entry.id in kinds:
            found[entry.id] = Materiality(entry.id, True, _CHECKED[kinds[entry.id]])
        else:
            found[entry.id] = Materiality(entry.id, False, None)
    return found


@dataclass(frozen=True)
class CaveatTouch:
    """What one caveat could move, for a page to rank it by.

    :ivar arms: The candidates whose comparison with the control it could move, in the input's order; None for every
        one (a caveat on the control's own evidence touches each), and empty for none.
    :ivar measures: The measures and judged dimensions it could move, by key; None for every one.
    :ivar questions: Whether it questions what a figure it touches means (who scored it, what else moved with it, which
        side of a line it falls on), so the call could turn on it. Any other says when or how much was read.
    :ivar cause: What raised it: caveats of one cause are one thing to a reader.
    """

    arms: tuple[str, ...] | None
    measures: tuple[str, ...] | None
    questions: bool
    cause: str


#: The kinds that question what a figure means: an instrument no person has checked, a second change on the same arm, a
#: pass not made of the same checks on every arm, a reading that sits on its line.
_QUESTIONS = frozenset(
    {
        "judge_uncalibrated",
        "judge_unstated",
        "judge_partly_uncalibrated",
        "confound",
        "apparatus",
        "unsettled",
        "pass_check_unread",
        "point_estimate",
        "borderline",
    }
)


def _read_against(report_input: ReportInput, against: str | None) -> Arm | None:
    """The arm the others are read against: the control; with none, the arm the page's table reads them against, else
    the campaign's reference."""
    base = report_input.base_arm
    if base is not None and base.role == "control":
        return base
    return next((arm for arm in report_input.arms if arm.id == against), base)


def _moved_settings(report_input: ReportInput, against: str | None = None) -> dict[str, frozenset[str]]:
    """The settings each arm runs at another value than the arm it is read against (:func:`_read_against`), by arm; empty
    where nothing names one. An arm leaves out a setting it shares with a control, and one the arm it is read against
    does not state is a difference."""
    base = _read_against(report_input, against)
    if base is None:
        return {}
    return {
        arm.id: frozenset(
            lever
            for lever in arm.settings
            if lever not in base.settings or level_of(base, lever) != level_of(arm, lever)
        )
        for arm in report_input.arms
        if arm.id != base.id
    }


def _under_test(report_input: ReportInput, caveat: Caveat) -> bool:
    """Whether a confound is only the change its comparisons test. With no control and no axis declared, every setting the
    arms differ on is raised against every comparison; but where each arm that moved this one moved nothing else, a gap
    can come from nothing else, so nothing is confounded. A campaign with a control states what it tests, and its
    confounds are read as they are raised."""
    if caveat.kind != "confound" or any(arm.role == "control" for arm in report_input.arms):
        return False
    dimension = caveat.id.partition(":")[2]
    setting = report_input.caveats.knobs.get(dimension) or _setting_named(dimension)
    moved = [settings for settings in _moved_settings(report_input).values() if setting in settings]
    named = any(dimension in contrast.confounds for contrast in report_input.contrasts)
    return bool(moved) and not named and all(settings == {setting} for settings in moved)


def _setting_named(dimension: str) -> str:
    """The setting a confound's key names, its namespace left off (``unverified_fold:resolved_provider_routing``)."""
    return dimension.rsplit(":", 1)[-1]


def _reasoned_apart(report_input: ReportInput, against: str | None) -> set[str]:
    """The arms whose share of output spent reasoning is as far from the arm they are read against as the confound names
    it from, in a campaign with no control, whose comparisons name no confound."""
    base = _read_against(report_input, against)
    if base is None or base.role == "control" or base.reasoning_ratio is None:
        return set()
    return {
        arm.id
        for arm in report_input.arms
        if arm.reasoning_ratio is not None
        and abs(float(arm.reasoning_ratio) - float(base.reasoning_ratio)) >= REASONING_SHARE_DIVERGENCE
    }


def _confound_touch(
    report_input: ReportInput, dimension: str, caveat_id: str, against: str | None = None
) -> CaveatTouch:
    """What a confound touches: the candidates whose contrasts name it, and, where it is a setting, those that differ
    from the arm they are read against in it and in another setting. One no contrast names and no arm sets could be on
    any arm. None of them where each arm that moved the setting moved nothing else: that is the change compared."""
    named = {contrast.arm for contrast in report_input.contrasts if dimension in contrast.confounds}
    if dimension == observed_mechanism_key(REASONING_RATIO_KEY):
        named |= _reasoned_apart(report_input, against)
    # A resolved setting folded into the one written into it is that one's change, so the two are one cause.
    knob = report_input.caveats.knobs.get(dimension)
    moved, setting = _moved_settings(report_input, against), knob or _setting_named(dimension)
    cause = f"confound:{knob}" if knob is not None else caveat_id
    if any(setting in settings for settings in moved.values()):
        tangled = {arm for arm, settings in moved.items() if setting in settings and settings - {setting}}
        arms = tuple(arm.id for arm in report_input.arms if arm.id in tangled | named)
        # Settings that changed together on the same arms are one tangle, whichever of them a caveat names.
        return CaveatTouch(arms, None, True, f"settings:{'|'.join(arms)}" if arms else cause)
    arms = tuple(arm.id for arm in report_input.arms if arm.id in named)
    return CaveatTouch(arms or None, None, True, cause)


def _rests_on(report_input: ReportInput, measure: str) -> set[str]:
    """The judged dimensions a measure's figure is made of: itself for a judged one; for the pass rate, the dimensions
    its aspects' pass rules count, and every one where an aspect does not say its rule and code alone does not grade
    it; none for a figure code reads."""
    if measure in report_input.judged:
        return {measure}
    if measure != TRIAL_PASS_NAME:
        return set()
    if not report_input.aspects:
        return set(report_input.judged)
    counted: set[str] = set()
    for aspect in report_input.aspects:
        if aspect.pass_rule is not None:
            counted |= set(aspect.pass_rule.dimensions)
        elif aspect.graded_by != "checked":
            counted |= set(report_input.judged)
    return counted


def _judge_touch(report_input: ReportInput, dimensions: tuple[str, ...], caveat_id: str) -> CaveatTouch:
    measures = [TRIAL_PASS_NAME, *report_input.judged]
    return CaveatTouch(
        None, tuple(key for key in measures if _rests_on(report_input, key) & set(dimensions)), True, caveat_id
    )


def caveat_touches(report_input: ReportInput, against: str | None = None) -> dict[str, CaveatTouch]:
    """What each caveat code assigns could move, by its id (this module's account).

    :param report_input: The report input.
    :param against: The arm the page's table reads the others against, by id, which stands for a control the campaign
        does not name; None for the reference it marks.
    :return: Every caveat :func:`every_caveat` lists, in its order.
    """
    control = next((arm.id for arm in report_input.arms if arm.role == "control"), None)
    subjects = {late_id(late): late_subject(report_input, late)[1] for late in report_input.caveats.late_criteria}
    stated = {entry.id: entry for entry in from_legacy(report_input)}
    found: dict[str, CaveatTouch] = {}
    for caveat in every_caveat(report_input):
        if caveat.kind == "judge_uncalibrated":
            found[caveat.id] = _judge_touch(report_input, tuple(report_input.judged), caveat.id)
        elif isinstance(caveat, ImpliedCaveat) and caveat.kind in ("judge_unstated", "judge_partly_uncalibrated"):
            found[caveat.id] = _judge_touch(report_input, caveat.measures, caveat.id)
        elif caveat.kind in ("confound", "apparatus"):
            found[caveat.id] = _confound_touch(report_input, caveat.id.partition(":")[2], caveat.id, against)
        elif caveat.kind == "late":
            measure = subjects.get(caveat.id)
            found[caveat.id] = CaveatTouch(None, (measure,) if measure else None, False, "late")
        else:
            named = caveat.arms if isinstance(caveat, ImpliedCaveat) else tuple(stated[caveat.id].arms)
            arms = None if not named or control in named else named
            measures = (TRIAL_PASS_NAME,) if caveat.kind in ("unsettled", "pass_check_unread") else None
            cause = caveat.kind if caveat.kind == "short_run" else caveat.id
            found[caveat.id] = CaveatTouch(arms, measures, caveat.kind in _QUESTIONS, cause)
    return found
