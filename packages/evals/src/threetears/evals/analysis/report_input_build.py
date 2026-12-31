"""The report input built from a campaign's own bundle.

:func:`report_input` reads a :class:`~threetears.evals.analysis.campaign_bundle.CampaignBundle` and returns the
:class:`~threetears.evals.analysis.report_input.ReportInput` the analyst and the renderer read. It is the
package's port of the report kit's adapter (``docs/eval-report-kit/adapters/bundle_to_report.py``), reading the
bundle's typed objects where the kit read a writer's message: no figure is parsed out of prose.

**Statistics are copied through, never recomputed.** Every reading, interval, contrast, floor and bar status, judge
tier and per-arm figure is the pipeline's own. Two things here are orderings, not figures: which failed trials are
shown as examples, and in what order (where the candidates lose most first), and which strata come first (most cases
first).

**Examples.** An uncounted input shows one failed trial per aspect, arm and stratum (and cause, with no judged
dimension), its excerpt the start of what the judge read. A wider pool (``per_slice``) shows up to that many per
slice, every slice's first before any slice's second, a slice's other cases before another repeat of one it shows; and
``excerpt="failure"`` cuts each excerpt around the failure rather than from the start: centred on the longest passage
the judge's reason quotes that the text holds, else the text's end, where the reply ends.

**Counted.** An analyst's input (``counted``) also carries tallies of the bundle's trials, never statistics: each
slice's failed trials (aspect, arm and stratum: every trial its pass rule failed, for any cause, as the scoreboard's
``failed`` counts them), so a page can say how many trials failed beside the examples it shows; each example's case
input and every judged dimension's reason (``Example.reasons``), where an example's ``reason`` is the primary
dimension's alone; and, for each two aspects, the cases both ran and those only one ran, by stored case id. A tally is
read over every trial of every case, whether the bundle holds its row or not, and left out where the bundle does not say
how each ended. Left out reads as not counted, never as none. Each aspect also states
how a trial on it passes (``Aspect.pass_rule``, with ``graded_by`` and ``description`` read from it), and each contrast
what its test counted, copied off its comparison: the cases each side read, whether it paired them and the arms'
correlation across them, so an analyst can say "paired over 60 cases". An uncounted input (the retired report planner's)
carries none of them, so a snapshot frozen without them digests as it did.

**Every arm, reading, contrast and caveat the bundle holds reaches the input.** An arm is named by its campaign label
everywhere, and carries the short name it declares (``Arm.short_name``), which ``{arm:<id>}`` prints. A choice's pair
readings sit on their aspect, a measurement's readings on its measures, and a contrast the pipeline could not test is
carried with its reason rather than dropped. On more than one aspect the by-arm maps read the lead aspect (the first
asked, else the first) and every other aspect's figures sit beside them.

**A measure's grade is what one observation of it is** (``Measure.grade``), read off what the measure is, never off
what kind of eval the campaign is. ``pass_fail``: each observation passes or fails and the measure is the share that
passed: every measure of the goal-state family (a check's own ``goal_state:<expression>``, each a 1 or a 0 by its
descriptor), a check by its descriptor (``MetricDescriptor.is_check``: a boolean with a better end, or a scorer graded
0 or 1), and a measurement's pass rate (a reading counting the trials that passed). ``class_label``: each observation
is a classification right or wrong, ``match`` and ``accuracy``, its 0 or 1. Every other measure carries none, a share
that grades no observation among them (pass^k, a label's precision, recall or F1, a reasoning share): its figure is not
a count of passes, so no binomial spread may be read on it. A graded measure with no unit reads on the share scale, so
it prints as a percent and a point of it is a percentage point.

**What the input does not carry.** A categorical or free-text measure is described, with no figure: it has none to
copy. Where one arm ran an aspect under more than one rig, its figures are its first rig's, and ``caveats.unreported``
says so.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from functools import partial
from types import MappingProxyType
from typing import Any, Literal

from threetears.evals.analysis.also_graded import also_graded
from threetears.evals.analysis.arms import writer_arms
from threetears.evals.analysis.asked import asked_parts, cut_asked
from threetears.evals.analysis.bundle.caps import capped_text
from threetears.evals.analysis.bundle.comparisons import described_measures, unread_ends
from threetears.evals.analysis.bundle.schema import (
    FLOOR_COST_MEASURE,
    SEPARATED_VERDICTS,
    TRIAL_PASS_NAME,
    UNVERIFIED_FOLD_PREFIX,
    AnalysisContextBundle,
    ArmCases,
    ArmCostSources,
    ArmPricing,
    ComparisonFamily,
    CostSourceSpend,
    DescriptiveContrast,
    FamilyComparison,
    JudgedArm,
    JudgedMeasure,
    TrialRow,
)
from threetears.evals.analysis.bundle.measures import JUDGED_HOST_DROP
from threetears.evals.analysis.bundle.trials import (
    case_outcomes,
    counts_every_trial,
    declared_pass_checks,
    holds_every_failure,
)
from threetears.evals.analysis.campaign_bundle import KIND_MEANS, CampaignBundle
from threetears.evals.analysis.cells import split_arms
from threetears.evals.analysis.aa_check import check_reading
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.campaign_readings import (
    AspectReading,
    PairReading,
    bar_unread,
    held_open,
    open_on_unread,
    reading_name,
)
from threetears.evals.analysis.floors import FloorStatus, floor_projection, floor_readings, floor_subject, read_floor
from threetears.evals.analysis.depth import REPEATS_FLOOR
from threetears.evals.analysis.depth import Precision as BundlePrecision
from threetears.evals.analysis.depth_reading import AspectDepth, aspect_depth
from threetears.evals.kernel.numbers import format_number
from threetears.evals.schema.reading_states import Coordinate, StateOf
from threetears.evals.analysis.comparison_luck import (
    Observations,
    cells_failed,
    cells_left_out,
    cells_read,
    cells_unknown,
    comparison_luck,
    cost_observations,
    luck_over_rigs,
    luck_called,
    luck_read,
    luck_unclaimed,
    luck_unread,
)
from threetears.evals.analysis.completeness import bundle_stopped_short, unfinished_opening
from threetears.evals.analysis.caveats import evidence_of, gate_of, raise_caveats, screen
from threetears.evals.analysis.report_input import (
    REPORT_INPUT_SCHEMA,
    SHARE_UNIT,
    ANALYST_ASPECT_FIELDS,
    ANALYST_CONTRAST_FIELDS,
    AlsoGraded,
    AlsoGradedArm,
    EveryCheck,
    UnreadPassCheck,
    ApparatusConfound,
    Arm,
    Aspect,
    BarRead,
    CallRead,
    DispositionRead,
    CaseOverlap,
    Caveats,
    Contrast,
    ContrastFamily,
    CostSource,
    CostSources,
    Criterion,
    Disclosure,
    Depth,
    Example,
    FailedTrials,
    FloorRate,
    FloorRead,
    GateRun,
    Judged,
    LateCriterion,
    Measure,
    Meta,
    NotCompared,
    PairRead,
    PassK,
    PassRule,
    Precision,
    Pricing,
    PriorInsight,
    Reading,
    ReportInput,
    RequestSettings,
    RunRig,
    ScoreboardRow,
    ShortRun,
    Stat,
    StoppedRuns,
    Stratum,
    Unanswered,
)
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.promise import promise
from threetears.evals.analysis.stats import INTERVAL_LEVEL, SIGNIFICANCE_ALPHA, contrast_samples
from threetears.evals.analysis.style import (
    check_held,
    declared_arm_names,
    declared_check_name,
    humanize,
    measure_name,
    measure_name_of,
    printed_arm_labels,
    trial_dimension,
)
from threetears.evals.kernel.analysis_measures import observed_name
from threetears.evals.kernel.campaign import VariantIndexEntry
from threetears.evals.kernel.evidence_tiers import JudgeEvidenceTier
from threetears.evals.kernel.host.bars import PassCriterion, pass_threshold_label
from threetears.evals.kernel.host.sweepables import CANDIDATE_MODEL_LEVER
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    MATCH_MEASURE,
    RUBRIC_FAMILY,
    MetricDescriptor,
    goal_check_measure,
    goal_check_of,
    reads_as_share,
)
from threetears.evals.kernel.scoring import PassStandard
from threetears.evals.kernel.surface import CellFacts
from threetears.evals.kernel.usage_capture import PRODUCTION_COST_SOURCES, ProductionCostSource

__all__ = ["report_input"]

#: How many failed trials the input shows as examples, at most.
EXAMPLES = 12

#: How much of a shown trial's excerpt the input keeps: the kit's cut.
EXAMPLE_EXCERPT_CHARS = 420

#: Where a shown trial's excerpt is cut from what the judge read: its start, or around the failure (this module's
#: Examples).
ExcerptAt = Literal["start", "failure"]

#: A passage a judge's reason quotes: between straight or curly double quotes.
_QUOTED = re.compile(r"[\"“]([^\"“”]+)[\"”]")

#: The shortest quoted passage an excerpt is centred on: a shorter one ("it", "the box") is found anywhere.
_QUOTE_FLOOR = 8

#: The quotation marks and apostrophes a reason may type one way and a reply another, read as one.
_FOLDED = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})

#: What a quoted passage's ends are trimmed of before it is found: the punctuation a quote carries off its sentence.
_QUOTE_TRIM = " \t\n,.;:!?—–-'"

#: What marks an excerpt's cut end.
_CUT = "…"

#: The rubric scale a judged measure's frozen measure scale stands for: ``ratio`` a pass rate, ``interval`` a 1 to 5
#: score.
_RUBRIC_SCALE_OF: dict[str, Literal["ordinal", "pass_fail"]] = {"ratio": "pass_fail", "interval": "ordinal"}

#: What a measure's definition is cut to, as the writer's view cuts it.
MEANING_CHARS = 200

#: The id of the stratum holding the cases that declare none.
UNSTRATIFIED = "unstratified"

#: Why no arm is compared on a measure a judge of the host's own scored, as a writer is told it.
JUDGED_BY_HOST = (
    "scored by a judge outside the campaign's rubric and claim checks, which is recorded and never compared"
)

#: A JSON escape left in a transcript's text, where a tool call's arguments were written as JSON: a surrogate pair, one
#: code point, or a one-character escape.
_ESCAPE = re.compile(r'\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\u[0-9a-fA-F]{4}|\\[nrt"\\/]')


# ---------------------------------------------------------------------- the report input


def report_input(
    bundle: CampaignBundle,
    *,
    provenance: str | None = None,
    examples: int = EXAMPLES,
    per_slice: int = 1,
    excerpt: ExcerptAt = "start",
    counted: bool = False,
    call: CallRead | None = None,
    dispositions: Sequence[DispositionRead] | None = None,
) -> ReportInput:
    """The report input for one campaign, read off its bundle, with its one caveat list and its first screen.

    :param bundle: The campaign's bundle.
    :param provenance: Where the bundle came from, as the masthead's provenance line says it; None says nothing.
    :param examples: The most failed trials to show.
    :param per_slice: The most failed trials to show per aspect, arm and stratum (this module's Examples).
    :param excerpt: Where each shown trial's excerpt is cut from: the start of what the judge read, or around the
        failure.
    :param counted: Whether the input also carries what is counted off the bundle's trials for an analyst (this
        module's Counted): each slice's failed trials, each example's case input, and which cases each two aspects
        share. An uncounted input carries none of them, so it digests as it did.
    :param call: The campaign's call as the first screen reads it; None reads the one the bundle was assembled with,
        if any.
    :param dispositions: What was decided about each arm, as the first screen reads it; None reads those the bundle
        was assembled with, if any.
    :return: The input.
    """
    built = _Builder(bundle).build(
        provenance=provenance, examples=examples, per_slice=per_slice, excerpt=excerpt, counted=counted
    )
    if call is None and bundle.first_screen is not None:
        call = bundle.first_screen.call
    if dispositions is None:
        dispositions = bundle.first_screen.dispositions if bundle.first_screen is not None else []
    # The list is raised off the input the bundle built, and the first screen read off the list: both are copied
    # onto the input, which the models check field by field already.
    caveats = raise_caveats(built, bundle)
    value = screen(built, caveats, gate=gate_of(bundle), call=call, evidence=evidence_of(bundle))
    value = value.model_copy(update={"dispositions": list(dispositions)})
    return built.model_copy(update={"caveat_list": caveats, "first_screen": value})


def _split_state(on: Mapping[Coordinate, int]) -> StateOf:
    """A scoreboard row's state where the cells keep its arm apart on ``on``: withheld, split, on the answering model
    where that is one of the coordinates (the one :meth:`_Builder._split_note` names first), else the first."""
    return StateOf(
        state="withheld", reason="split", coordinate="served_model" if "served_model" in on else next(iter(on))
    )


class _Builder:
    """Reads one campaign bundle into a report input, naming every arm by its campaign label."""

    def __init__(self, bundle: CampaignBundle) -> None:
        self.bundle = bundle
        keys = {entry.variant_key for aspect in bundle.aspects for entry in aspect.variant_index}
        keys |= {key for arm in bundle.arms for key in bundle.arm_keys(arm)}
        self.labels: dict[str, str] = {key: bundle.label_of(key) for key in sorted(keys)}
        self.trial_ids = {where: trial for trial, where in bundle.trial_ids().items()}
        asked = [aspect for aspect in bundle.aspects if aspect.question_declared]
        #: The aspect the by-arm maps read: the first the campaign asks about, else the first.
        self.lead: AnalysisContextBundle = asked[0] if asked else bundle.aspects[0]
        #: The aspects in the order the input reads them: the lead first, then the rest in the campaign's order.
        self.ordered = [self.lead, *(aspect for aspect in bundle.aspects if aspect is not self.lead)]
        self.unreported: list[str] = []

    def arm(self, variant_key: str) -> str:
        """The label of the arm ``variant_key`` names."""
        if variant_key not in self.labels:
            self.labels[variant_key] = self.bundle.label_of(variant_key)
        return self.labels[variant_key]

    def build(
        self, *, provenance: str | None, examples: int, per_slice: int, excerpt: ExcerptAt, counted: bool
    ) -> ReportInput:
        """The whole input."""
        bundle = self.bundle
        judged = self.judged()
        primary = self.primary_judged(judged)
        strata = self.strata()
        shown = self.examples(primary, strata, examples, per_slice=per_slice, excerpt=excerpt, inputs=counted)
        tallies: dict[str, object] = (
            {
                "failed_trials": self.failed_trials(),
                "case_overlap": self.case_overlap(),
                "exploratory": self.exploratory(),
                "descriptive": self.descriptive(),
                "cost_sources": self.cost_sources(),
            }
            if counted
            else {}
        )
        return ReportInput.model_validate(
            {
                "schema": REPORT_INPUT_SCHEMA,
                "meta": self.meta(provenance),
                "arms": self.arms(),
                "aspects": [self.aspect(aspect, counted=counted) for aspect in bundle.aspects],
                "floors": self.floors(),
                "bars": self.bars(),
                "guardrails": self.guardrails(),
                "criteria": self.criteria(),
                "scoreboard": self.scoreboard(self.lead),
                "measures": self.measures(),
                "judged": judged,
                "primary_judged": primary,
                "contrasts": self.contrasts(counted=counted),
                "contrast_families": self.families(),
                "strata": strata,
                "examples": shown,
                "caveats": self.caveats(counted=counted),
                "lever_names": bundle.lever_names,
                "unset_means": {
                    lever: facts.unset_means
                    for lever, facts in bundle.lever_facts.items()
                    if facts.unset_means is not None
                },
                "prior_insights": [
                    PriorInsight(statement=insight.statement, confidence=insight.confidence)
                    for insight in bundle.aspects[0].prior_insights
                ],
                "also_graded": self.also_graded(),
                **tallies,
                # Only where a run recorded its rig, so an input over runs that recorded none carries no key.
                **({"apparatus": apparatus} if (apparatus := self.apparatus()) is not None else {}),
            }
        )

    # ------------------------------------------------------------------ what the campaign was

    def meta(self, provenance: str | None) -> Meta:
        """The masthead's facts: the campaign, its question and kind, its design and when it ran."""
        bundle = self.bundle
        created = [summary.created_at for aspect in bundle.aspects for summary in aspect.run_summaries]
        promised = promise(bundle.aspects, pairs=any(one.p_holm is not None for one in bundle.readings.pairs))
        return Meta(
            campaign=bundle.name,
            question=bundle.declaration.question or None,
            behavior=bundle.behavior,
            kind=bundle.kind,
            kind_means=KIND_MEANS[bundle.kind],
            design_shape=self.lead.design.shape,
            run_date=max(created)[:10] if created else None,
            provenance=provenance,
            synthetic=False,
            volume_per_month=bundle.declaration.volume_per_month,
            called_at_most=promised.at_most,
            called_unknown=promised.unknown,
            ran_apart=promised.apart,
        )

    def arms(self) -> list[Arm]:
        """Every arm by its label: its role, served model, variant key, settings and reasoning share.

        A candidate's settings are its model and every lever it holds at another level than the control; the
        control's, and a choice's arms', are their model and the levers the arms differ on.
        """
        bundle = self.bundle
        entries = {entry.variant_key: entry for aspect in bundle.aspects for entry in aspect.variant_index}
        described = writer_arms(list(entries.values()))
        # writer_arms types its values as object
        listed: list[dict[str, Any]] = described["arms"]  # type: ignore[assignment]
        differing = {arm["variant_key"]: dict(arm["levels"]) for arm in listed}
        served = self.served_models()
        ratios = self.reasoning_ratios()
        control = bundle.control()
        control_levers = self.levers(control.variant_key, entries) if control is not None else {}
        facts = bundle.lever_facts
        arms: list[Arm] = []
        seen: set[str] = set()
        roles = {key: arm.role for arm in bundle.arms for key in bundle.arm_keys(arm)}
        references = {arm.variant_key for arm in bundle.arms if arm.reference}
        declared = declared_arm_names(bundle.arms)
        # The name each arm is printed by: a label a person gave as written, one code computed by the display rule.
        printed = printed_arm_labels(bundle)
        for key in [*(arm.variant_key for arm in bundle.arms), *entries]:
            label = self.arm(key)
            if label in seen:
                continue
            seen.add(label)
            levers = self.levers(key, entries)
            name = printed.get(key, label)
            model = served.get(label) or levers.pop(CANDIDATE_MODEL_LEVER, (None, None))[1]
            levers.pop(CANDIDATE_MODEL_LEVER, None)
            if roles.get(key) != "control" and control is not None:
                settings = {
                    axis: display
                    for axis, (digest, display) in levers.items()
                    if control_levers.get(axis, (None, None))[0] != digest
                }
            else:
                settings = {axis: display for axis, display in differing.get(key, {}).items()}
                settings.pop(CANDIDATE_MODEL_LEVER, None)
            # Only where declared, so a view dumping what was set carries no key for an arm naming none.
            declared_name: dict[str, Any] = {"short_name": declared[key]} if key in declared else {}
            # Whether the arm is one thing, where the bundle's design read it: what raises a withheld reading.
            identity = next(
                (
                    arm.identity
                    for aspect in self.ordered
                    for arm in aspect.design.contrasts
                    if arm.variant_key == key and arm.identity is not None
                ),
                None,
            )
            texts = {
                axis: whole
                for axis in settings
                if axis in levers and axis in facts and (whole := facts[axis].texts.get(levers[axis][0])) is not None
            }
            arms.append(
                Arm(
                    id=label,
                    name=name,
                    setting_texts=texts,
                    role="control" if roles.get(key) == "control" else "challenger",
                    served_model=model,
                    variant_key=key,
                    settings={"model": model, **settings},
                    reasoning_ratio=ratios.get(label),
                    identity=identity,
                    reference=key in references,
                    **declared_name,
                )
            )
        return arms

    def levers(self, variant_key: str, entries: Mapping[str, VariantIndexEntry]) -> dict[str, tuple[str, str]]:
        """Each lever an arm ran, applicable to its kind: ``axis -> (digest, display)``; from its campaign arm, else
        its variant's index entry."""
        arm = next((arm for arm in self.bundle.arms if arm.variant_key == variant_key), None)
        held = arm.levers if arm is not None and arm.levers is not None else None
        if held is None:
            entry = entries.get(variant_key)
            held = entry.named_levers if entry is not None and entry.levels_unavailable is None else {}
        return {axis: (level.content_hash, level.display) for axis, level in held.items() if level.not_of_kind is None}

    def served_models(self) -> dict[str, str]:
        """The model that served each arm, by label, from the first aspect that recorded one."""
        served: dict[str, str] = {}
        for aspect in self.ordered:
            for row in aspect.arm_served_models:
                if row.served_models:
                    served.setdefault(self.arm(row.variant_key), ", ".join(row.served_models))
        return served

    def reasoning_ratios(self) -> dict[str, float]:
        """Each arm's share of output spent reasoning, by label, from the first aspect that measured it."""
        ratios: dict[str, float] = {}
        for aspect in self.ordered:
            for reading in aspect.arm_mechanisms:
                if reading.covariate == "reasoning_ratio" and reading.mean is not None:
                    ratios.setdefault(self.arm(reading.variant_key), reading.mean)
        return ratios

    # ------------------------------------------------------------------ aspects and their readings

    def aspect(self, aspect: AnalysisContextBundle, *, counted: bool) -> Aspect:
        """One aspect: its question, margin, readings, pair readings and depth; an analyst's (``counted``) with how a
        trial on it passes."""
        declared = aspect.declared
        label = aspect.aspect
        depth = aspect_depth(aspect, self.arm)
        pass_k = [
            PassK(
                where=subject.where,
                k=subject.k,
                common_depth=subject.common_depth,
                shares_no_case=subject.shares_no_case,
                unmeasured_for=subject.unmeasured_for,
                said=subject.lines(),
            )
            for subject in depth.subjects
            if subject.compared and subject.common_depth is not None
        ]
        return Aspect(
            id=label,
            name=aspect.short_name or label,
            definition=aspect.definition,
            margin=declared.margin if declared is not None else None,
            asked=aspect.question_declared,
            exploratory_measures=list(aspect.reading_scope.exploratory_measures),
            readings=[self.reading(row) for row in self.bundle.readings.on_aspect(label)],
            depth={
                arm: Depth(
                    cases=held.cases,
                    trials=held.trials,
                    repeats_per_case=[held.repeats_min, held.repeats_median, held.repeats_max],
                )
                for arm, held in depth.arms.items()
            }
            or None,
            pass_k=pass_k or None,
            pairs=[self.pair(pair) for pair in self.bundle.readings.pairs if pair.aspect == label],
            scoreboard=None if aspect is self.lead else self.scoreboard(aspect),
            looks=aspect.reading_scope.looks,
            aa=[check for check in aspect.checks if check.against == "identical_arms"],
            **_analyst_only(ANALYST_ASPECT_FIELDS, counted, lambda: self.how_trials_pass(aspect, depth)),
        )

    def how_trials_pass(self, aspect: AnalysisContextBundle, depth: AspectDepth) -> dict[str, Any]:
        """How a trial on the aspect passes, as an analyst's input states it: its pass rule, who grades it and the
        rule in a sentence."""
        # The depth pass^k is read at, compared across arms or not: the rule's label names it as every surface does.
        rule = self.pass_rule(aspect, k=next((subject.k for subject in depth.subjects), None))
        return {"description": _pass_rule_sentence(rule), "graded_by": _graded_by(rule), "pass_rule": rule}

    def pass_rule(self, aspect: AnalysisContextBundle, *, k: int | None) -> PassRule:
        """How a trial on the aspect passes, as the bundle's census decided it (``read_trial``): every check, every
        capability dimension at the behavior's threshold, a boundary dimension apart, or only those its design declares
        a pass is made of; and the trials that passed with nothing to fail them."""
        threshold = aspect.frontier.rubric_threshold
        declared = declared_pass_checks(aspect.declared)
        standard = PassStandard(threshold=threshold, catalog=aspect.measure_catalog, pass_checks=declared)
        judged = [measure for measure in aspect.judged_measures if measure.family == RUBRIC_FAMILY]
        graded = sorted(measure.name for measure in judged if measure.axis == "capability")
        dimensions = [name for name in graded if standard.holds(name)]
        every = sorted(
            name
            for name, descriptor in aspect.measure_catalog.items()
            if goal_check_of(name) is not None or name == MATCH_MEASURE or descriptor.is_check
        )
        checks = [name for name in every if standard.holds(name)]
        guardrails = [name for name in every if name not in checks and aspect.measure_catalog[name].guardrail]
        named = [check_held(name, aspect.measure_catalog[name]) for name in checks if goal_check_of(name) is None]
        criteria: list[PassCriterion] = []
        if any(goal_check_of(name) is not None for name in checks):
            criteria.append("goal_checks")
        if dimensions:
            criteria.append("rubric")
        return PassRule(
            criteria=criteria,
            threshold=threshold,
            label=pass_threshold_label(k, threshold, criteria=criteria, checks=named, declared=len(declared)),
            dimensions=dimensions,
            boundary=sorted(measure.name for measure in judged if measure.axis == "boundary"),
            checks=checks,
            named_checks=named,
            no_criterion=sum(row.no_criterion for row in aspect.scoreboard),
            declared=bool(declared),
            outside=[name for name in (*every, *graded) if name not in {*checks, *dimensions, *guardrails}],
            guardrail_checks=guardrails,
        )

    def also_graded(self) -> list[AlsoGraded]:
        """Each check an aspect's declared pass leaves out, once, over the aspects that do
        (:func:`~threetears.evals.analysis.also_graded.also_graded`)."""
        catalog = {
            name: described for aspect in self.bundle.aspects for name, described in aspect.measure_catalog.items()
        }
        return [
            AlsoGraded(
                check=check.name,
                held_as=check_held(check.name, catalog[check.name])
                if check.name in catalog and goal_check_of(check.name) is None
                else None,
                aspects=list(check.aspects),
                arms={
                    self.arm(key): AlsoGradedArm(
                        passed=arm.passed,
                        graded=arm.graded,
                        rate=arm.rate,
                        missing=list(arm.missing),
                        apart=list(arm.apart),
                    )
                    for key, arm in check.arms.items()
                },
            )
            for check in also_graded(self.bundle.aspects)
        ]

    def reading(self, row: AspectReading) -> Reading:
        """One candidate's reading on its aspect, as code read it."""
        return Reading(
            arm=row.arm_label,
            reading=row.reading,
            change=row.change,
            within_interval=row.within_interval,
            within_level=row.within_level,
            within_margin=row.within_margin,
            interval=row.interval,
            confidence=row.confidence,
            p_holm=row.p_holm,
            margin=row.margin,
            control_passed=f"{row.control_passed} of {row.control_trials}",
            arm_passed=f"{row.arm_passed} of {row.arm_trials}",
            cases=[row.control_cases, row.arm_cases],
            paired_cases=row.paired_cases,
            confirmatory=row.confirmatory,
            why=row.reason or None,
            precision=self.precision(row.precision),
            open_on_unread=open_on_unread(row, self.of_aspect(row.aspect)),
            held_open=held_open(row, self.of_aspect(row.aspect)),
        )

    def pair(self, pair: PairReading) -> PairRead:
        """Two arms of a choice on one aspect, as code read them."""
        return PairRead(
            arms=(pair.first_label, pair.second_label),
            change=pair.change,
            interval=pair.interval,
            confidence=pair.confidence,
            p_holm=pair.p_holm,
            ahead=pair.ahead_label,
            confirmatory=pair.confirmatory,
            passed=(f"{pair.first_passed} of {pair.first_trials}", f"{pair.second_passed} of {pair.second_trials}"),
            cases=(pair.first_cases, pair.second_cases),
            paired_cases=pair.paired_cases,
            why=pair.reason or None,
            precision=self.precision(pair.precision),
            open_on_unread=bool(open_on_unread(pair, self.of_aspect(pair.aspect))),
            held_open=held_open(pair, self.of_aspect(pair.aspect)),
        )

    def precision(self, precision: BundlePrecision | None) -> Precision | None:
        """What limits a reading's interval, each arm by its label."""
        if precision is None:
            return None
        return Precision(
            half_width=precision.half_width,
            own_half_width={self.arm(key): width for key, width in precision.half_widths.items()},
            limited_by=self.arm(precision.limited_by) if precision.limited_by is not None else None,
            between_case_share=precision.between_share,
            means=REPEATS_FLOOR,
            case_spread=precision.case_spread,
        )

    def floors(self) -> list[FloorRead]:
        """Every floor's status on every candidate, as code read it."""
        return [
            FloorRead(
                floor=status.floor,
                aspect=status.aspect,
                arm=status.arm_label,
                status=status.status,
                reading=status.reading,
                speaks_for=status.reading
                if status.reading is not None
                else ("the pass rate" if status.margin is not None else "the cost per reply"),
                interval=status.interval,
                worst_drop=status.worst_drop,
                margin=status.margin,
                short_by=status.short_by,
                to_settle=[
                    FloorRate(reading=rate.reading, change=rate.change, cases=rate.cases, case_spread=rate.case_spread)
                    for rate in status.to_settle
                ],
                open_on_unread=self.floor_on_unread(status),
                # Worded here, the rate named as the floor read it off its aspect: the readings hold it by its key.
                reason=status.reason(
                    floor_subject(status.decision, self.of_aspect(status.aspect)),
                    control=self.bundle.readings.control_label,
                ),
            )
            for status in self.bundle.readings.floors
        ]

    def floor_on_unread(self, status: FloorStatus) -> bool:
        """Whether only trials that were not read keep a floor open, by the projection a page sizes it by."""
        aspect, control = self.of_aspect(status.aspect), self.bundle.readings.control
        floor = next((held for held in self.bundle.declaration.floors if held.key == status.floor), None)
        if status.status != "unclear" or control is None or floor is None:
            return False
        figures = floor_readings(aspect, control, status.arm)
        if all(rate.unknown is None for rate in figures.rates):
            return False
        verdict = read_floor(
            floor, figures, control=self.bundle.readings.control_label or control, candidate=status.arm_label
        )
        projection = floor_projection(verdict)
        return status.decision.unknown_passes is not None or (
            projection is not None and projection.if_observed.kind == "unread"
        )

    def bars(self) -> list[BarRead]:
        """Every arm against every absolute bar, as code read it."""
        return [
            BarRead(
                aspect=status.aspect,
                arm=status.arm_label,
                measure=status.measure,
                bar=status.bar,
                direction=status.direction,
                status=status.status,
                value=status.value,
                interval=status.interval,
                # Worded here, the measure named as its aspect's catalog names it: the readings hold its key.
                why=status.reason(
                    reading_name(self.of_aspect(status.aspect), status.measure),
                    unread=bar_unread(status, self.of_aspect(status.aspect)),
                ),
            )
            for status in self.bundle.readings.bars
        ]

    def of_aspect(self, label: str) -> AnalysisContextBundle:
        """The evidence of the aspect the label names."""
        return next(aspect for aspect in self.bundle.aspects if aspect.aspect == label)

    def guardrails(self) -> list[dict[str, object]]:
        """Every guardrail check on every aspect, as the pipeline read it, each arm by its label."""
        return [
            {
                "aspect": aspect.aspect,
                "arm": self.arm(check.contrast.variant_key),
                "control": self.arm(check.control.variant_key),
                "reading": check.reading,
                "name": check.name,
                "higher_is_better": check.higher_is_better,
                "delta": check.delta,
                "interval": list(check.interval) if check.interval is not None else None,
                "margin": check.margin,
                "margin_declared": check.margin_declared,
                "decision": check.decision,
                **({} if check.count is None else {"count": check.count.model_dump()}),
            }
            for aspect in self.bundle.aspects
            for check in aspect.guardrails.checks
        ]

    def criteria(self) -> list[Criterion]:
        """Every absolute threshold the campaign declares: each aspect's bars, each naming the aspect it is declared
        on, whose figures it reads. A floor is read against the control, not a threshold, so it is a floor, never a
        criterion."""
        return [
            Criterion(
                id=f"{aspect.aspect}/bar/{bar.measure_id}",
                kind="bar",
                # A bar on a goal check names it by its text; its figures stand under the check's measure.
                measure=checked
                if (checked := goal_check_measure(bar.measure_id)) in aspect.measure_catalog
                else bar.measure_id,
                direction=bar.direction,
                threshold=bar.threshold,
                aspect=aspect.aspect,
            )
            for aspect in self.bundle.aspects
            if aspect.declared is not None
            for bar in aspect.declared.design.bars
        ]

    def scoreboard(self, aspect: AnalysisContextBundle) -> dict[str, ScoreboardRow]:
        """How each arm's trials came out on one aspect, by label. An arm split on a coordinate of its identity
        (:func:`~threetears.evals.analysis.cells.split_arms`) has no one count of passes or failures, so its row
        carries none, and, where the answering model splits it, no cost per reply either: its trials are two cells',
        and ``caveats.unreported`` says why, as for its cell (:meth:`cells`)."""
        split = split_arms(aspect.cells)
        for key, on in split.items():
            self._split_note(aspect, self.arm(key), on)
        return {
            self.arm(row.variant_key): ScoreboardRow(
                ran=row.ran,
                lost=row.lost,
                usable=row.usable,
                passed=None if row.variant_key in split else row.passed,
                failed={} if row.variant_key in split else row.failed,
                cases=row.cases,
                reply_cost_usd=None if "served_model" in split.get(row.variant_key, {}) else row.reply_cost_usd,
                test_cost_usd=row.test_cost_usd,
                # Only where a role counted them: None for an arm none counted for, which its document leaves out.
                unanswered={
                    held.role: Unanswered(
                        retried=held.retried,
                        lost=held.lost,
                        reasons=held.reasons,
                        calls=held.calls,
                        share=held.share,
                        uncounted=held.results_uncounted,
                    )
                    for held in row.unanswered
                }
                if row.unanswered
                else None,
                # None where the census read none, which the row leaves out of its document.
                pricing=_pricing(row.pricing),
                # None where the aspect declares no pass checks, or where the arm has no one count of passes.
                every_check=EveryCheck(passed=held.passed, usable=held.usable)
                if (held := row.held_every_check) is not None and row.variant_key not in split
                else None,
                unread_pass_checks={
                    key: UnreadPassCheck(**short.model_dump()) for key, short in row.unread_pass_checks.items()
                },
                # The typed fact a reader withholds the row's counts by: never the counts' absence, which an input
                # that never stated them shares.
                state=_split_state(split[row.variant_key]) if row.variant_key in split else None,
            )
            for row in aspect.scoreboard
        }

    def apparatus(self) -> list[RunRig] | None:
        """The rig each run was measured with, aspect by aspect in the input's order and each aspect's runs in its run
        summaries' order, for each run whose summary carries one; None where none does, so the input carries no key."""
        held: list[RunRig] = []
        for aspect in self.ordered:
            arms = [
                *([aspect.design.control_arm] if aspect.design.control_arm is not None else []),
                *aspect.design.contrasts,
            ]
            arm_of = {run: arm.variant_key for arm in arms for run in arm.run_ids}
            for summary in aspect.run_summaries:
                rig = summary.apparatus
                if rig is None:
                    continue
                key = arm_of.get(summary.run_id)
                asked = rig.judge_asked_settings
                held.append(
                    RunRig(
                        run=summary.run_id,
                        arm=self.arm(key) if key is not None else None,
                        aspect=aspect.aspect,
                        judges=rig.effective_judges,
                        judge_asked=(
                            RequestSettings(
                                max_tokens=asked.max_tokens,
                                reasoning_max_tokens=asked.reasoning_max_tokens,
                                reasoning_effort=asked.reasoning_effort,
                                strict_output=asked.strict_output,
                            )
                            if asked is not None
                            else None
                        ),
                        judge_temperature=rig.judge_temperature,
                        simulator=rig.simulator_model,
                        measure_latency=rig.measure_latency,
                        arm_schedule=rig.arm_schedule,
                        cell_concurrency=rig.cell_concurrency,
                        execution_modes=rig.execution_modes,
                        rubric_scales=rig.rubric_scales,
                        disclosure=(
                            Disclosure(values=rig.run_disclosure.values, statements=rig.run_disclosure.statements)
                            if rig.run_disclosure is not None
                            else None
                        ),
                    )
                )
        return held or None

    # ------------------------------------------------------------------ measures and judged dimensions

    def cells(self, aspect: AnalysisContextBundle) -> dict[str, CellFacts]:
        """Each arm's cell on one aspect, by label: its first rig's where it ran under more than one, which
        ``caveats.unreported`` then says. An arm whose results there were answered by more than one candidate model
        holds a cell per model under one rig and has NO cell here: none of them is the arm's, so its figures are
        withheld and ``caveats.unreported`` says why."""
        cells: dict[str, CellFacts] = {}
        rigs: dict[str, int] = {}
        split = split_arms(aspect.cells)
        for cell in aspect.cell_measures:
            label = self.arm(cell.variant_key)
            if cell.variant_key in split:
                self._split_note(aspect, label, split[cell.variant_key])
                continue
            cells.setdefault(label, cell)
            rigs[label] = rigs.get(label, 0) + 1
        for label, count in rigs.items():
            if count > 1:
                note = f"{label} ran {aspect.aspect} under {count} rigs; its figures here are its first rig's."
                if note not in self.unreported:
                    self.unreported.append(note)
        return cells

    def _split_note(self, aspect: AnalysisContextBundle, label: str, on: Mapping[Coordinate, int]) -> None:
        """Say once, in ``caveats.unreported``, why the arm ``label``, split on ``on``, has no figure on ``aspect``."""
        if "served_model" in on:
            note = (
                f"{label}'s results on {aspect.aspect} were answered by more than one candidate model, or "
                f"by one no response named, so they are read per model in {on['served_model']} cells and no "
                f"figure is given for {label} there."
            )
        else:
            note = (
                f"{label}'s runs on {aspect.aspect} were read under more than one definition of a host "
                f"measure, or under none recorded, so they are read per definition in "
                f"{on['measure_definition']} cells and no figure is given for {label} there."
            )
        if note not in self.unreported:
            self.unreported.append(note)

    def measures(self) -> dict[str, Measure]:
        """Every measure the cells carry: what it is, and each arm's figure on the lead aspect and on every other.

        A categorical or free-text measure is described where the catalog describes it, with no figure. A
        measurement's readings carry figures no cell does (the trials' own pass rate): each joins its measure.

        A measure whose figures carry an interval states its level: every per-arm interval the bundle holds is read
        at :data:`~threetears.evals.analysis.stats.INTERVAL_LEVEL`, a cell summary's
        (:func:`~threetears.evals.analysis.stats.proportion_interval` for a rate,
        :func:`~threetears.evals.analysis.stats.observed_mean_interval` for a mean) and a measurement's pass rate's
        (:func:`~threetears.evals.analysis.stats.pooled_rate_interval`) alike.
        """
        facts: dict[str, dict[str, Any]] = {}
        figures: dict[str, dict[str, dict[str, Stat]]] = {}
        for aspect in self.ordered:
            for label, cell in self.cells(aspect).items():
                for summary in cell.measures.measures:
                    if summary.texts or summary.categories:
                        if summary.name in aspect.measure_catalog:
                            facts.setdefault(summary.name, self.measure_facts(aspect, summary.name))
                        continue
                    point = summary.rate if summary.rate is not None else summary.mean
                    tail = summary.bad_tail() if summary.higher_is_better is False else None
                    figures.setdefault(summary.name, {}).setdefault(aspect.aspect, {})[label] = Stat(
                        mean=point,
                        ci=(summary.ci_low, summary.ci_high)
                        if summary.ci_low is not None and summary.ci_high is not None
                        else None,
                        n=summary.n,
                        n_cases=summary.n_independent,
                        p95=tail,
                    )
                    facts.setdefault(summary.name, self.measure_facts(aspect, summary.name))
            split = split_arms(aspect.cells)
            for measured in self.bundle.readings.measures:
                # An arm read per answering model has no figure of its own (`cells`), so none is filled in for it
                # from readings frozen before they withheld it.
                if measured.aspect != aspect.aspect or measured.arm in split:
                    continue
                held = figures.setdefault(measured.measure, {}).setdefault(aspect.aspect, {})
                if measured.arm_label not in held:
                    held[measured.arm_label] = Stat(
                        mean=measured.value, ci=measured.interval, n=measured.trials, n_cases=measured.cases
                    )
                described = aspect.measure_catalog.get(measured.measure)
                grade = (
                    "pass_fail" if measured.passed is not None else _grade(described) if described is not None else None
                )
                facts.setdefault(
                    measured.measure,
                    {
                        "label": reading_name(aspect, measured.measure),
                        "unit": measure_unit(described, grade) if described is not None else None,
                        "higher_is_better": measured.higher_is_better,
                        "grade": grade,
                    },
                )
        level = _level(INTERVAL_LEVEL)
        return {
            name: Measure(
                **held,
                per_arm=figures.get(name, {}).get(self.lead.aspect, {}),
                by_aspect={label: arms for label, arms in figures.get(name, {}).items() if label != self.lead.aspect},
                level=level
                if any(stat.ci is not None for arms in figures.get(name, {}).values() for stat in arms.values())
                else None,
            )
            for name, held in sorted(facts.items())
        }

    def measure_facts(self, aspect: AnalysisContextBundle, name: str) -> dict[str, Any]:
        """What one measure is, as the page names it: its name, unit, direction, merit axis, definition and grade
        (:func:`_grade`; a goal-state check the catalog does not describe is still a check's pass rate)."""
        facts = aspect.measure_catalog.get(name)
        check = goal_check_of(name)
        # The writer reads this label: a declared name, else the expression, as the writer's recorded runs read it.
        # The page names an undeclared check at render time (``figure_keys.input_check_name``).
        label = (declared_check_name(aspect.goal_check_names, name) or check) if check is not None else None
        if facts is None:
            return {"label": label, "grade": "pass_fail" if check is not None else None}
        grade = _grade(facts)
        return {
            "label": label if label is not None else measure_name(name, facts.reader_name),
            "unit": measure_unit(facts, grade),
            "higher_is_better": facts.higher_is_better,
            "merit_axis": facts.merit_axis,
            "means": capped_text(facts.reader_prose or facts.description or "", MEANING_CHARS) or None,
            "grade": grade,
        }

    def judged(self) -> dict[str, Judged]:
        """Every judged dimension: its scale, tier, judge and calibration, and each arm's mean on the lead aspect and
        on every other."""
        tiers = {
            (tier.rubric_dim, _of_units(aspect, tier)): tier
            for aspect in reversed(self.ordered)
            for tier in aspect.judge_evidence_tiers
        }
        per_unit = self.per_unit()
        # What a dimension was answered on, as the bundle froze it beside its scores: a ratio scale is a pass rate, an
        # interval one 1 to 5. A dimension no judge tier covers (the reserved dual-score axes among them) still has it.
        described = {
            measure.name: _RUBRIC_SCALE_OF[measure.scale]
            for aspect in reversed(self.ordered)
            for measure in aspect.judged_measures
            if measure.scale in _RUBRIC_SCALE_OF
        }
        figures: dict[str, dict[str, dict[str, Stat]]] = {}
        evidence: dict[str, str] = {}
        for aspect in self.ordered:
            for label, cell in self.cells(aspect).items():
                for reading in cell.judged:
                    figures.setdefault(reading.dimension, {}).setdefault(aspect.aspect, {})[label] = Stat(
                        mean=reading.mean, sem=reading.sem, n=reading.n, n_cases=reading.n_independent
                    )
                    evidence.setdefault(reading.dimension, reading.evidence_tier)
        # Each judge's checks, as the bundle's judged measures hold them, each once: what raises a judge not checked.
        checks: dict[str, list[Check]] = {}
        for aspect in self.ordered:
            for measure in aspect.judged_measures:
                held = checks.setdefault(measure.name, [])
                held.extend(check for check in measure.checks if check not in held)
        # A claim reading, as the lead aspect's judged measures hold it: its criterion, its reader name, whether it is
        # withheld, and each arm's cells lost, pending, past the web budget and with no stored web check. A unit
        # dimension's rate likewise: its dimension, its reader name, whether it is withheld, and each arm's units and
        # cells lost.
        claimed = {measure.name: measure for measure in self.lead.judged_measures if measure.instrument is not None}
        united = {measure.name: measure for measure in self.lead.judged_measures if measure.unit_dim is not None}
        judged: dict[str, Judged] = {}
        for dimension, by_aspect in figures.items():
            tier = tiers.get((dimension, per_unit.get(dimension, False)))
            claim = claimed.get(dimension)
            unit = united.get(dimension)
            read = claim or unit
            per_arm = by_aspect.get(self.lead.aspect, {})
            if read is not None and read.withheld is not None:
                per_arm = {label: stat.model_copy(update={"state": read.withheld}) for label, stat in per_arm.items()}
            judged[dimension] = Judged(
                label=read.reader_name if read is not None else None,
                scale=tier.scale if tier is not None else described.get(dimension),
                tier=evidence[dimension],
                judge_model=tier.judge_model if tier is not None else None,
                calibration=tier.calibration.state if tier is not None else None,
                calibration_ratings=tier.calibration.n if tier is not None else None,
                agreement=tier.calibration.agreement if tier is not None else None,
                per_arm=per_arm,
                checks=checks.get(dimension, []),
                by_aspect={label: arms for label, arms in by_aspect.items() if label != self.lead.aspect},
                **(_claim_counts(claim, self.arm) if claim is not None else {}),
                **(_unit_counts(unit, self.arm) if unit is not None else {}),
            )
        return judged

    def per_unit(self) -> dict[str, bool]:
        """Whether each judged dimension is read per unit, as the first aspect reading it does, the lead's first: two
        aspects' templates may ask one criterion of whole outputs and of units, each with a judge's tier of its own,
        and a dimension's row states the tier of what it reads."""
        read: dict[str, bool] = {}
        for aspect in self.ordered:
            for measure in aspect.judged_measures:
                read.setdefault(measure.name, measure.unit_dim is not None)
        return read

    def primary_judged(self, judged: Mapping[str, Judged]) -> str | None:
        """The judged dimension the examples are failures on: one a floor reads, else the first pass/fail one, else
        the first; a reserved axis (``__outcome__``) only when nothing else is judged. Never a unit dimension's rate:
        a trial scores none, so no trial fails on it."""
        scored = [dimension for dimension in judged if judged[dimension].unit_dim is None]
        named = [dimension for dimension in scored if not dimension.startswith("__")] or scored
        floored = [status.reading for status in self.bundle.readings.floors if status.reading in named]
        passing = [dimension for dimension in named if judged[dimension].scale == "pass_fail"]
        chosen = floored or passing or named
        return chosen[0] if chosen else None

    # ------------------------------------------------------------------ contrasts

    def contrasts(self, *, counted: bool) -> list[Contrast]:
        """Every corrected contrast against the control, aspect by aspect, each aspect's separated ones first; an
        analyst's (``counted``) with the cases each test read, whether it paired them, and how often luck would do it."""
        contrasts: list[Contrast] = []
        for aspect in self.bundle.aspects:
            rows: list[tuple[tuple[int, float], Contrast]] = []
            for family in aspect.multiple_comparisons.families:
                for comparison in family.comparisons:
                    rank = (
                        0 if comparison.verdict in SEPARATED_VERDICTS else 1,
                        comparison.p_adjusted if comparison.p_adjusted is not None else 1.0,
                    )
                    rows.append((rank, self.contrast(aspect, family, comparison, counted=counted)))
            contrasts.extend(contrast for _, contrast in sorted(rows, key=lambda row: row[0]))
        return contrasts

    def exploratory(self) -> list[Contrast]:
        """Every contrast beside the ones the question is decided on, aspect by aspect, the least likely by luck first,
        so a clear difference nobody asked about leads the listing instead of hiding in a table; with no control, every
        one :meth:`side_by_side` reads on a measure with a better direction."""
        found: list[Contrast] = []
        for aspect in self.bundle.aspects:
            found.extend(row for row in self.side_by_side(aspect) if not self.undirected(aspect, row))
            family = aspect.multiple_comparisons.exploratory
            if family is None:
                continue
            rows = [self.contrast(aspect, family, comparison, counted=True) for comparison in family.comparisons]
            found.extend(sorted(rows, key=lambda row: (row.luck is None, row.luck)))
        return found

    def descriptive(self) -> list[Contrast]:
        """Every arm against the control on every measure with no better direction, aspect by aspect, the least likely by
        luck first. A bundle assembled before they were compared holds each arm's mean and nothing case by case, so its
        contrasts state the difference of the means, no luck, and why."""
        found: list[Contrast] = []
        for aspect in self.bundle.aspects:
            held = aspect.multiple_comparisons.descriptive
            rows = [self.described(aspect, one) for one in held] if held else self.described_by_means(aspect)
            rows += [row for row in self.side_by_side(aspect) if self.undirected(aspect, row)]
            found.extend(sorted(rows, key=lambda row: (row.luck is None, row.luck)))
        return found

    def base(self) -> str | None:
        """The arm every other is read against, by label: the control, else the arm the campaign marks its reference."""
        control = self.bundle.control()
        marked = control if control is not None else next((arm for arm in self.bundle.arms if arm.reference), None)
        return self.arm(marked.variant_key) if marked is not None else None

    def side_by_side(self, aspect: AnalysisContextBundle) -> list[Contrast]:
        """In a campaign with no control, an aspect's arms compared over the cases they share, the least likely by luck
        first: a pair of pass rates the campaign is decided on holds the luck it is called by, any other comparison is a
        lead, and each one's reason says which.

        Each arm against the campaign's reference on everything the bundle holds case by case. With no arm marked, every
        pair of arms on what page one's table opens on (the pass rate, cost per reply and the primary judged dimension),
        the arm the campaign lists later against the earlier. Pairs grow with the square of the arms, so past
        :data:`_EVERY_PAIR` arms each is read against the first listed alone: the campaign's own order, never the arm
        that came out best, which would build the luckiest arm's luck into every figure.
        """
        held = aspect.multiple_comparisons.arm_cases
        if not held or self.bundle.control() is not None:
            return []
        base, order = self.base(), [arm.id for arm in self.arms()]
        named = {arm: [cell for cell in held if self.arm(cell.variant_key) == arm] for arm in order}
        ran = [arm for arm in order if named[arm]]
        against = [base] if base is not None else ran if len(ran) <= _EVERY_PAIR else ran[:1]
        opens = {TRIAL_PASS_NAME, FLOOR_COST_MEASURE, self.primary_judged(self.judged())}
        rows = [
            self.apart(aspect, kind, name, (first, second))
            for control in against
            for arm in ran
            if arm != control and (base is not None or ran.index(arm) > ran.index(control))
            for first in named.get(control, [])
            for second in named[arm]
            if first.apparatus_class_id == second.apparatus_class_id
            for kind, names in first.values.items()
            for name in names
            if name in second.values.get(kind, {}) and (base is not None or name in opens)
        ]
        return sorted(rows, key=lambda row: (row.luck is None, row.luck))

    def undirected(self, aspect: AnalysisContextBundle, contrast: Contrast) -> bool:
        """Whether neither direction of a contrast's measure is better."""
        return contrast.kind == "measure" and contrast.measure in described_measures(aspect.measure_catalog)

    def apart(
        self,
        aspect: AnalysisContextBundle,
        kind: Literal["trial", "measure", "judged"],
        name: str,
        cells: tuple[ArmCases, ArmCases],
    ) -> Contrast:
        """One arm against another on one reading, from what each scored case by case."""
        (before, after), counts, paired = cells_read(cells, kind, name)
        ends = unread_ends((kind, name), aspect.measure_catalog, aspect.judged_measures)
        base, arm = cells
        delta = math.fsum(after) / len(after) - math.fsum(before) / len(before)
        luck = luck_read(
            (before, after) if paired else None,
            counts,
            cells_unknown(cells, kind, name, ends=ends),
            edge=SIGNIFICANCE_ALPHA,
        )
        left_out = cells_left_out(cells, kind, name) if ends is None else None
        failed = cells_failed(cells, kind, name, favoured=_favoured(aspect, kind, name, delta))
        if failed and left_out is not None:
            luck = luck_unclaimed(luck, left_out, (base.ran or 0, arm.ran or 0))
        luck = self._claimed(aspect, kind, base.variant_key, arm.variant_key, luck)
        return Contrast(
            arm=self.arm(arm.variant_key),
            control=self.arm(base.variant_key),
            kind=kind,
            measure=name,
            aspect=aspect.aspect,
            verdict="untested",
            delta=delta,
            reason=_PAIR_DECIDES if "luck_over" in luck else _PAIR_LEADS if luck.get("lead") else _PAIR_HELD,
            n_cases=len(after),
            control_n_cases=len(before) if len(before) != len(after) else None,
            paired=paired,
            aa=_aa_check(aspect.checks, check_reading(kind, name), arm.variant_key),
            **luck,
            unread_left_out=left_out,
            failed_left_out=failed or None,
        )

    def _claimed(
        self, aspect: AnalysisContextBundle, kind: str, control: str, arm: str, luck: dict[str, Any]
    ) -> dict[str, Any]:
        """What two arms' contrast holds of luck in a campaign with no control. A choice is decided on the pass rate of
        every pair of arms, so such a pair holds the figure and the interval it is called by; everything else is a lead."""
        versions = aspect.versions_counted
        if versions is not None and {control, arm} & set(versions.late):
            return luck_unread(luck, "late")
        if versions is not None and any(versions.waits_on(control, arm)):
            return luck_unread(luck, "unfinished")
        looks = aspect.reading_scope.looks
        readings = self.bundle.readings
        pairs = [one for one in readings.pairs if kind == "trial" and one.aspect == aspect.aspect]
        pair = next((one for one in pairs if {one.first, one.second} == {control, arm}), None)
        if pair is None or pair.p_holm is None or "luck" not in luck:
            return {**luck, "lead": True}
        if looks is not None and looks.past_plan is not None:
            return luck_unread(luck, "spent")
        way = 0.01 if pair.first == arm else -0.01
        ends = None if pair.interval is None else (pair.interval[0] * way, pair.interval[1] * way)
        called = luck_called(
            luck,
            figure=pair.p_holm,
            alone=pair.p,
            ends=None if ends is None else (min(ends), max(ends)),
            over=readings.family_size,
            turned_round=False,
        )
        return {**called, "own_level": _level(pair.confidence)}

    def described(self, aspect: AnalysisContextBundle, one: DescriptiveContrast) -> Contrast:
        """One descriptive contrast, from its per-case values."""
        paired = one.test == "paired"
        cases = one.contrast.n_cases
        luck = luck_read(
            one.case_values if paired and one.case_values is not None else None,
            one.case_observations,
            edge=SIGNIFICANCE_ALPHA,
        )
        return Contrast(
            arm=self.arm(one.contrast.variant_key),
            control=self.arm(one.control.variant_key),
            kind="measure",
            measure=one.name,
            aspect=aspect.aspect,
            verdict="untested",
            delta=_apart(one.control.mean, one.contrast.mean),
            reason=_NO_BETTER_END,
            n_cases=cases,
            control_n_cases=one.control.n_cases if one.control.n_cases != cases else None,
            paired=paired,
            lead=True,
            **luck,
        )

    def described_by_means(self, aspect: AnalysisContextBundle) -> list[Contrast]:
        """An aspect's descriptive contrasts where the bundle compared none: each arm's stated mean less the control's."""
        control = next((arm.id for arm in self.arms() if arm.role == "control"), None)
        measures, found = self.measures(), []
        for name in described_measures(aspect.measure_catalog):
            measure = measures.get(name)
            if measure is None:
                continue
            stats = measure.per_arm if aspect is self.lead else measure.by_aspect.get(aspect.aspect, {})
            against = stats.get(control) if control is not None else None
            if against is None or against.mean is None:
                continue
            found += [
                Contrast(
                    arm=arm,
                    control=control,
                    kind="measure",
                    measure=name,
                    aspect=aspect.aspect,
                    verdict="untested",
                    delta=_apart(against.mean, stat.mean),
                    reason=f"{_NO_BETTER_END} {_NOT_BY_CASE}",
                )
                for arm, stat in stats.items()
                if arm != control and stat.mean is not None
            ]
        return found

    def cost_sources(self) -> dict[str, dict[str, CostSources]]:
        """What each arm's cost per reply is made of, by aspect and arm (:func:`_cost_parts`), against the control's, or
        the reference's where the campaign has no control.

        An arm whose cost is withheld (:meth:`scoreboard`, split on the answering model) has no parts either, and an
        aspect no arm of which holds them is left out: a bundle read before the split was is not one that spent nothing.
        """
        found: dict[str, dict[str, CostSources]] = {}
        base = self.base()
        for aspect in self.bundle.aspects:
            split = split_arms(aspect.cells)
            held = {
                self.arm(row.variant_key): (row.variant_key, row.cost_sources)
                for row in aspect.scoreboard
                if row.cost_sources is not None and "served_model" not in split.get(row.variant_key, {})
            }
            against = held.get(base) if base is not None else None
            if held:
                found[aspect.aspect] = {
                    arm: _cost_parts(sources, None, [])
                    if against is None or arm == base
                    else _cost_parts(sources, against[1], cost_observations(aspect, against[0], key))
                    for arm, (key, sources) in held.items()
                }
        return found

    def contrast(
        self, aspect: AnalysisContextBundle, family: ComparisonFamily, comparison: FamilyComparison, *, counted: bool
    ) -> Contrast:
        """One comparison of an arm against the control, as the report input holds it, with the interval its margin is
        read on where that is another than the one it is called on."""
        reading = check_reading(comparison.reading, comparison.name)
        declared = aspect.declared
        on_the_pass = comparison.reading == "trial" or comparison.whole_pass
        margined = comparison.equivalence_margin is not None or (
            on_the_pass and declared is not None and declared.margin is not None
        )
        by_margin = comparison.bounded_interval if margined and family.bounded_level is not None else None
        aa = _aa_check(aspect.checks, reading, comparison.contrast.variant_key)
        return Contrast(
            arm=self.arm(comparison.contrast.variant_key),
            control=self.arm(comparison.control.variant_key),
            kind=comparison.reading,
            measure=comparison.name,
            aspect=aspect.aspect,
            verdict=comparison.verdict,
            delta=comparison.delta,
            interval=comparison.interval,
            level=_level(family.interval_level),
            own_level=_level(comparison.interval_level),
            margin_interval=by_margin,
            margin_level=_level(family.bounded_level) if by_margin is not None else None,
            within_margin=comparison.within_margin,
            p_adjusted=comparison.p_adjusted,
            materiality=comparison.materiality,
            confounds=[confound.dimension for confound in comparison.mechanism_confounds],
            # Stored words, verbatim: the input's digest is its snapshot's id, so a reworded reason would mint a new
            # snapshot of unchanged evidence. A page rewords it.
            reason=comparison.untested_reason or comparison.not_separated_reason,
            **_analyst_only(ANALYST_CONTRAST_FIELDS, counted, partial(_test_counts, comparison)),
            **(comparison_luck(aspect, comparison) if counted else {}),
            unread_left_out=comparison.unread_left_out,
            failed_left_out=comparison.failed_left_out or None,
            aa=aa,
            state=_set_aside_by(aa, comparison),
        )

    def families(self) -> list[ContrastFamily]:
        """Every family of contrasts corrected together, with the level each of its intervals is read at."""
        return [
            ContrastFamily(
                aspect=aspect.aspect,
                merit_axes=list(family.merit_axes),
                correction=family.correction,
                alpha=family.alpha,
                family_size=family.family_size,
                disclosure=family.disclosure,
                level=_level(family.interval_level),
                decides=family.decided_by is not None,
            )
            for aspect in self.bundle.aspects
            for family in aspect.multiple_comparisons.families
        ]

    # ------------------------------------------------------------------ strata and examples

    def strata(self) -> list[Stratum]:
        """Every stratum of every aspect with each arm's judged means in it, the most cases first."""
        strata: list[Stratum] = []
        for aspect in self.ordered:
            rows: dict[str, dict[str, Any]] = {}
            for label, cell in self.cells(aspect).items():
                for held in cell.strata:
                    name = held.stratum if held.stratum is not None else UNSTRATIFIED
                    row = rows.setdefault(name, {"n_cases": held.n_cases, "per_arm": {}})
                    row["per_arm"][label] = {
                        reading.dimension: Stat(mean=reading.mean, sem=reading.sem, n=reading.n)
                        for reading in held.judged
                    }
            strata.extend(
                Stratum(
                    id=name,
                    name=aspect.stratum_names.get(name),
                    aspect=aspect.aspect,
                    n_cases=row["n_cases"],
                    per_arm=row["per_arm"],
                )
                for name, row in rows.items()
            )
        return sorted(strata, key=lambda stratum: -(stratum.n_cases or 0))

    def examples(
        self,
        primary: str | None,
        strata: Sequence[Stratum],
        limit: int,
        *,
        per_slice: int = 1,
        excerpt: ExcerptAt,
        inputs: bool = False,
    ) -> list[Example]:
        """Failed trials to show: on the primary judged dimension, up to ``per_slice`` per arm and stratum, candidates
        first and the strata where the candidates lose most on it first; with no judged dimension, failed trials, up
        to ``per_slice`` per arm, stratum and cause, candidates first. Every slice's first comes before any slice's
        second, and a slice's other cases before another repeat of a case it shows. With ``inputs``, each carries the
        start of what its case asked."""
        control = self.bundle.control()
        control_label = control.label if control is not None else None
        loss = _loss(strata, primary, control_label) if primary is not None else {}
        trials = [(aspect, trial) for aspect in self.ordered for trial in aspect.trials]

        def failed(trial: TrialRow) -> bool:
            return _in_example_pool(trial, primary)

        def order(item: tuple[AnalysisContextBundle, TrialRow]) -> tuple[bool, float, str]:
            aspect, trial = item
            return (
                self.arm(trial.arm) == control_label,
                -loss.get((aspect.aspect, trial.stratum or UNSTRATIFIED), 0.0),
                trial.stratum or "",
            )

        by_slice: dict[tuple[str, str, str | None, str | None], list[tuple[AnalysisContextBundle, TrialRow]]] = {}
        for aspect, trial in sorted(trials, key=order):
            if failed(trial):
                key = (aspect.aspect, self.arm(trial.arm), trial.stratum, None if primary is not None else trial.cause)
                by_slice.setdefault(key, []).append((aspect, trial))
        picks = [_distinct_cases_first(held)[:per_slice] for held in by_slice.values()]
        rounds = (pick[turn] for turn in range(per_slice) for pick in picks if turn < len(pick))
        return [self.example(aspect, trial, primary, excerpt, inputs=inputs) for aspect, trial in rounds][:limit]

    def example(
        self, aspect: AnalysisContextBundle, trial: TrialRow, primary: str | None, at: ExcerptAt, *, inputs: bool
    ) -> Example:
        """One failed trial as an example, its excerpt cut where ``at`` says; with ``inputs``, the start of what its
        case asked (its own words before any world state: :func:`~threetears.evals.analysis.asked.cut_asked`) and every
        judged dimension's reason."""
        reason = _reason(trial, primary, aspect)
        text = _unescaped(trial.excerpt)
        cut = text[:EXAMPLE_EXCERPT_CHARS] if at == "start" else _failure_excerpt(text, reason, EXAMPLE_EXCERPT_CHARS)
        asked = _asked_unescaped(trial.first_input) if inputs else ""
        return Example(
            trial=self.trial_ids.get((aspect.aspect, trial.trial_id), trial.trial_id),
            case=trial.case_label,
            stratum=trial.stratum,
            aspect=aspect.aspect,
            arm=self.arm(trial.arm),
            repeat=trial.repeat,
            reason=reason,
            excerpt=cut or None,
            outcome=trial.cause,
            input=cut_asked(asked, EXAMPLE_EXCERPT_CHARS, _started) or None,
            # Every judged dimension's reason, the primary's among them, for an analyst; none where the trial was judged
            # on none, or for an uncounted input, which carries the primary's alone.
            reasons=_reasons(trial) if inputs else None,
        )

    # ------------------------------------------------------------------ counted off the trials

    def failed_trials(self) -> list[FailedTrials]:
        """Each slice's failed trials, every trial its pass rule failed for any cause, as the scoreboard's ``failed``
        counts them, over every trial of every case
        (:func:`~threetears.evals.analysis.bundle.trials.case_outcomes`); a slice of an aspect whose bundle does not
        say how each ended is left out, so it reads as not counted."""
        arms = {arm.id: index for index, arm in enumerate(self.arms())}
        counts: dict[tuple[str, str, str | None], int] = {}
        for aspect in self.ordered:
            if not (counts_every_trial(aspect) or holds_every_failure(aspect)):
                continue
            for case in case_outcomes(aspect):
                for board, ended in zip(aspect.scoreboard, case.arms, strict=True):
                    if ended:
                        key = (aspect.aspect, self.arm(board.variant_key), case.stratum)
                        counts[key] = counts.get(key, 0) + sum(state == "failed" for state, _ in ended)
        place = {aspect.aspect: index for index, aspect in enumerate(self.ordered)}
        ordered = sorted(counts, key=lambda key: (place[key[0]], arms.get(key[1], len(arms)), key[1], key[2] or ""))
        return [
            FailedTrials(aspect=aspect, arm=arm, stratum=stratum, failed=counts[aspect, arm, stratum])
            for aspect, arm, stratum in ordered
        ]

    def case_overlap(self) -> list[CaseOverlap]:
        """For each two aspects, in the input's aspect order, the distinct cases both ran and those only one ran, by
        stored case id; a pair either of whose aspects does not say how every trial ended is left out, since a case
        all of whose trials its bundle left out is missing from its set."""
        aspects = self.bundle.aspects
        cases = {aspect.aspect: {case.case_id for case in case_outcomes(aspect)} for aspect in aspects}
        whole = [aspect.aspect for aspect in aspects if counts_every_trial(aspect)]
        return [
            CaseOverlap(
                aspects=(first, second),
                shared=len(cases[first] & cases[second]),
                only_first=len(cases[first] - cases[second]),
                only_second=len(cases[second] - cases[first]),
            )
            for index, first in enumerate(whole)
            for second in whole[index + 1 :]
        ]

    # ------------------------------------------------------------------ caveats

    def caveats(self, *, counted: bool) -> Caveats:
        """Every disclosure the flag and the method section may need, each said once across the aspects."""
        late: dict[tuple[str, str | None, str, str | None, str | None], list[str]] = {}
        tiers: dict[str, str] = {}
        confounds: dict[str, str] = {}
        apparatus: dict[str, ApparatusConfound] = {}
        latency: dict[str, None] = {}
        short: dict[str, ShortRun] = {}
        unreported: dict[str, None] = {}
        per_unit = self.per_unit()
        for aspect in self.ordered:
            for criterion in aspect.reading_scope.late_criteria:
                late.setdefault(
                    (
                        criterion.criterion,
                        criterion.name,
                        criterion.page_date() or "not recorded",
                        criterion.aspect,
                        criterion.reading,
                    ),
                    [],
                ).append(aspect.aspect)
            for tier in aspect.judge_evidence_tiers:
                # Listed by dimension, so a dimension read both ways lists the tier its own row states.
                of_units = _of_units(aspect, tier)
                if per_unit.get(tier.rubric_dim, of_units) == of_units:
                    tiers.setdefault(tier.rubric_dim, tier.tier)
            for dimension in _confounds_named(aspect):
                if dimension in aspect.confound_catalog:
                    confounds.setdefault(dimension, aspect.confound_catalog[dimension])
            for confound in aspect.apparatus_confounds:
                apparatus.setdefault(
                    confound.dimension,
                    ApparatusConfound(
                        dimension=confound.dimension,
                        kind=confound.kind,
                        status=confound.status,
                        level_values=dict(confound.level_values),
                        threshold=confound.threshold,
                    ),
                )
            if aspect.latency_contended:
                latency.setdefault(aspect.latency_contended)
            runs = _run_arms(aspect)
            for run, note in aspect.short_runs.items():
                key = runs.get(run)
                short.setdefault(run, ShortRun(run=run, arm=self.arm(key) if key is not None else None, note=note))
            for observation in aspect.telemetry.measures.unreported_observations:
                unreported.setdefault(observation)
            for negative in aspect.negative_values:
                unreported.setdefault(
                    negative.sentence(measure_name_of(aspect, negative.measure), self.arm(negative.variant_key))
                )
        for note in self.unreported:
            unreported.setdefault(note)
        # What stopped each run that did not finish, as the aspect's own page opens with it, named by its aspect
        # where the campaign reads several.
        several = len(self.ordered) > 1
        unfinished = [
            f"On {aspect.aspect}: {opening[1]}" if several else opening[1]
            for aspect in self.ordered
            if (opening := unfinished_opening(aspect, self.arm)) is not None
        ]
        return Caveats(
            late_criteria=[
                LateCriterion(criterion=criterion, name=name, set_at=set_at, aspect=aspect, reading=reading, aspects=on)
                for (criterion, name, set_at, aspect, reading), on in late.items()
            ],
            judge_tiers=tiers,
            confounds=confounds,
            apparatus_confounds=list(apparatus.values()),
            latency=" ".join(latency) or None,
            short_runs=list(short.values()),
            unreported=list(unreported),
            not_compared=self.not_compared(),
            knobs={
                dimension: knob
                for dimension in confounds
                if dimension.startswith(UNVERIFIED_FOLD_PREFIX)
                and (facts := self.bundle.lever_facts.get(dimension.removeprefix(UNVERIFIED_FOLD_PREFIX))) is not None
                and (knob := facts.knob) is not None
            },
            unfinished=unfinished,
            stopped=self.stopped() if counted else [],
        )

    def not_compared(self) -> list[NotCompared]:
        """The measures the runs recorded and the bundle dropped with a reason, each with the aspects that recorded it: a
        measure somebody declared, which may be the one the campaign was run for. A number nobody described carries no
        reason and is no measure a question could be asked of."""
        held: dict[str, NotCompared] = {}
        for aspect in self.ordered:
            for observation in aspect.telemetry.measures.unreported_observations:
                measure = observed_name(observation)
                reason = observation.removeprefix(measure).strip().removeprefix("(").removesuffix(")")
                if not reason:
                    continue
                known = held.setdefault(
                    measure,
                    NotCompared(
                        measure=measure,
                        name=aspect.unreported_names.get(measure) or humanize("dimension", measure),
                        aspects=[],
                        why=JUDGED_BY_HOST if reason.startswith(JUDGED_HOST_DROP) else reason,
                    ),
                )
                known.aspects.append(aspect.aspect)
        return list(held.values())

    def stopped(self) -> list[StoppedRuns]:
        """Each aspect's runs that did not finish, with how many of the aspect's planned results are missing."""
        found: list[StoppedRuns] = []
        for aspect in self.ordered:
            short = bundle_stopped_short(aspect)
            if short is None:
                continue
            planned = [summary.n_planned for summary in aspect.run_summaries]
            missing = [summary.n_missing for summary in aspect.run_summaries]
            found.append(
                StoppedRuns(
                    aspect=aspect.aspect,
                    runs=[
                        GateRun(run=one.run_id, status=one.status, ended_because=one.reason) for one in short.endings
                    ],
                    planned=None if None in planned else sum(count or 0 for count in planned),
                    missing=None if None in missing else sum(count or 0 for count in missing),
                )
            )
        return found


def _grade(facts: MetricDescriptor) -> Literal["pass_fail", "class_label"] | None:
    """What one observation of a measure is, by its descriptor (this module's grade rule): ``pass_fail`` for the
    goal-state family and a check, ``class_label`` for ``match`` and ``accuracy``, else None."""
    if facts.name in (MATCH_MEASURE, ACCURACY_MEASURE):
        return "class_label"
    if facts.family == "goal_state" or facts.is_check:
        return "pass_fail"
    return None


def measure_unit(facts: MetricDescriptor, grade: str | None) -> str | None:
    """A measure's unit as the input states it: a share on 0 to 1 that declares none (a host's fraction,
    ``value_range=(0, 1)``) is a share, which carries its "%" on every page (number rule 4), read by the one test the
    code and aspect pages read it by (:func:`~threetears.evals.kernel.metrics.reads_as_share`); a graded measure's
    share is its grade's, and any other its declared unit."""
    return SHARE_UNIT if grade is None and reads_as_share(facts) else facts.unit


def _analyst_only(declared: frozenset[str], counted: bool, fields: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """The fields only an analyst's input states (``declared``, the input contract's one list of them): ``fields()``
    on an analyst's (``counted``) input, none on a planner's.

    :raises RuntimeError: ``fields()`` fills other fields than the contract declares, which would teach a planner a
        key its input never states, or hand it one it was never meant to read.
    """
    if not counted:
        return {}
    filled = fields()
    if set(filled) != declared:
        raise RuntimeError(
            f"the analyst-only fields built {sorted(filled)} are not the ones declared {sorted(declared)}"
        )
    return filled


#: Why a contrast on a measure with no better direction carries no verdict.
_NO_BETTER_END = "Neither direction is better on this measure, so it is described and never tested."

#: What a contrast in a campaign with no control is to it: a pair of arms' pass rates it is decided on, any other
#: comparison, or one a run or a late version holds back.
_PAIR_DECIDES = (
    "The campaign names no control: it is decided on the pass rate of every two arms, and this is one of those."
)
_PAIR_LEADS = "The campaign names no control and is not decided on this comparison: a lead."
_PAIR_HELD = "The campaign names no control, and nothing is claimed of this comparison."

#: The most arms every pair of which is compared where no arm is the reference: 28 pairs.
_EVERY_PAIR = 8

#: Why one of them carries no luck either, where its bundle holds no figure case by case.
_NOT_BY_CASE = "Its figures case by case are not held, so how often luck alone would do this is not known."


def _apart(control: float | None, arm: float | None) -> float | None:
    return None if control is None or arm is None else arm - control


def _favoured(
    aspect: AnalysisContextBundle, kind: Literal["trial", "measure", "judged"], name: str, delta: float
) -> Literal[0, 1] | None:
    """Which of two arms a gap on a reading favours, the one read against (0) or the compared one (1); None for no gap,
    and where neither end of the reading is better."""
    if kind == "measure":
        higher = aspect.measure_catalog[name].higher_is_better
    else:
        higher = next((judged.higher_is_better for judged in aspect.judged_measures if judged.name == name), True)
    if higher is None or not delta:
        return None
    return 1 if (delta > 0) == higher else 0


#: How far, as a share of the whole cost gap, sources may move against it and still leave the rest a share each: past it,
#: "a share of the gap" is a share of what is left after they cancel, which no reader means by it.
_AGAINST_THE_GAP = 0.05

#: The sources a cost is stated by: each on its own, then the tools and the models they call together.
_STATED_SOURCES: Mapping[str, tuple[ProductionCostSource, ...]] = MappingProxyType(
    {
        "candidate": ("candidate",),
        "inner_agent": ("inner_agent",),
        "external": ("external",),
        "tools": ("inner_agent", "external"),
    }
)


def _cost_parts(
    arm: ArmCostSources, control: ArmCostSources | None, observations: Sequence[Observations]
) -> CostSources:
    """An arm's cost per reply by source; beside each, against ``control`` (None for the control itself), its change,
    that change's luck, and its share of the gap where the gap has shares (:func:`_gap_shares`). ``observations`` is how
    many replies each case's cost averages (:func:`~threetears.evals.analysis.comparison_luck.cost_observations`)."""
    shares = _gap_shares(arm, control, observations) if control is not None else {}

    def part(sources: tuple[ProductionCostSource, ...]) -> CostSource:
        usd, unpriced = _spent(arm, sources), max(_of(arm, source).unpriced for source in sources)
        if control is None:
            return CostSource(usd=usd, unpriced=unpriced)
        theirs = _spent(control, sources)
        priced = not any(_of(side, source).unpriced for side in (arm, control) for source in sources)
        return CostSource(
            usd=usd,
            unpriced=unpriced,
            gap_share=min(1.0, math.fsum(shares[source] for source in sources)) if shares else None,
            change=None if usd is None or theirs is None else usd - theirs,
            luck=_cost_luck(control, arm, sources, observations) if priced else None,
        )

    return CostSources(replies=arm.replies, **{name: part(sources) for name, sources in _STATED_SOURCES.items()})


def _gap_shares(
    arm: ArmCostSources, control: ArmCostSources, observations: Sequence[Observations]
) -> dict[ProductionCostSource, float]:
    """Each source's share of the gap between two arms' costs, summing to 1; none where the gap has no such shares.

    A gap luck could easily give is not made of anything, and one whose luck is withheld is not shown to be more. Nor is
    one left over after sources cancelled: with one arm's own calls dearer and its tools cheaper by more, the tools
    would read as 135% of the gap. A small move the other way (:data:`_AGAINST_THE_GAP`) is let through as no part of
    it, so "its tools are all of it" can still be said.
    """
    if any(_of(side, source).unpriced for side in (arm, control) for source in PRODUCTION_COST_SOURCES):
        return {}
    luck = _cost_luck(control, arm, PRODUCTION_COST_SOURCES, observations)
    gap = arm.total - control.total
    if luck is None or luck > LUCK_EDGE or not gap:
        return {}
    moved = {
        source: ((_of(arm, source).usd or 0.0) - (_of(control, source).usd or 0.0)) / gap
        for source in PRODUCTION_COST_SOURCES
    }
    if -math.fsum(min(0.0, share) for share in moved.values()) > _AGAINST_THE_GAP:
        return {}
    along = math.fsum(max(0.0, share) for share in moved.values())
    return {source: max(0.0, share) / along for source, share in moved.items()}


def _of(arm: ArmCostSources, source: ProductionCostSource) -> CostSourceSpend:
    spend: CostSourceSpend = getattr(arm, source)
    return spend


def _spent(arm: ArmCostSources, sources: Collection[ProductionCostSource]) -> float | None:
    """Some sources' dollars per reply together; None where one is not known."""
    dollars = [_of(arm, source).usd for source in sources]
    known = [usd for usd in dollars if usd is not None]
    return math.fsum(known) if len(known) == len(dollars) else None


def _cost_luck(
    control: ArmCostSources,
    arm: ArmCostSources,
    sources: Collection[ProductionCostSource],
    observations: Sequence[Observations],
) -> float | None:
    """How often luck alone would set two arms' spend on some sources this far apart; None where the arms are not paired,
    and where the luck of their cost is withheld under any rig, by the one rule that withholds it
    (:func:`~threetears.evals.analysis.comparison_luck.luck_over_rigs`)."""
    first, second, paired = contrast_samples(_by_case(control, sources), _by_case(arm, sources))
    if not paired:
        return None
    return luck_over_rigs((first, second), observations)


def _by_case(arm: ArmCostSources, sources: Collection[ProductionCostSource]) -> dict[str, float]:
    """Some sources' dollars per reply in each case, summed."""
    places = [place for place, source in enumerate(PRODUCTION_COST_SOURCES) if source in sources]
    return {case: math.fsum(spent[place] for place in places) for case, spent in arm.by_case.items()}


def _test_counts(comparison: FamilyComparison) -> dict[str, Any]:
    """What a contrast's test counted: the cases each side read, one mean per case (the control's only where they
    differ), whether it paired them, and the arms' correlation across the paired cases."""
    control, arm = comparison.control.n_cases, comparison.contrast.n_cases
    return {
        "n_cases": arm,
        "control_n_cases": control if control != arm else None,
        "paired": None if comparison.test is None else comparison.test == "paired",
        "pairing_r": comparison.pairing_correlation.r if comparison.pairing_correlation is not None else None,
    }


def _graded_by(rule: PassRule) -> Literal["judged", "checked"] | None:
    """Judged where a rubric dimension counts toward a pass, checked where checks alone do, else neither."""
    return "judged" if rule.dimensions else "checked" if rule.checks else None


def _counted_by_arm(
    measure: JudgedMeasure, arm: Callable[[str], str], count: Callable[[JudgedArm], int]
) -> dict[str, int]:
    """``count`` of each of ``measure``'s arms, by arm label, where it is not 0."""
    found: dict[str, int] = {}
    for held in measure.arms:
        if count(held):
            found[arm(held.variant_key)] = found.get(arm(held.variant_key), 0) + count(held)
    return found


def _of_units(aspect: AnalysisContextBundle, tier: JudgeEvidenceTier) -> bool:
    """Whether a tier is of the units of an aspect's outputs: as it says, or, in a bundle stored before a tier said so,
    as the aspect's measure of that dimension does (``unit_dim``). A bundle holding a tier that says it is one needs no
    inference: its others are of whole outputs."""
    return tier.per_unit or (
        any(measure.name == tier.rubric_dim and measure.unit_dim is not None for measure in aspect.judged_measures)
        and not any(other.per_unit and other.rubric_dim == tier.rubric_dim for other in aspect.judge_evidence_tiers)
    )


def _claim_counts(measure: JudgedMeasure, arm: Callable[[str], str]) -> dict[str, Any]:
    """A claim reading's criterion and its arms' cells lost, pending, unread by the host's reader, silent, with
    nothing able to check their claims, past the web budget, lost to a failed web step and read from a recorded web, by arm label, each where any arm has one; and
    on a grounded share each arm's bracket, where it has one."""

    def by_arm(count: Callable[[JudgedArm], int]) -> dict[str, int]:
        return _counted_by_arm(measure, arm, count)

    return {
        "instrument": measure.instrument,
        "higher_is_better": measure.higher_is_better,
        "lost": by_arm(lambda held: held.n_claim_lost),
        "resolved": {
            arm(held.variant_key): held.resolved_mean for held in measure.arms if held.resolved_mean is not None
        },
        "pending": by_arm(lambda held: held.n_claim_pending),
        "unread": by_arm(lambda held: held.n_claim_unread),
        "silent": by_arm(lambda held: held.n_claim_silent),
        "unchecked": by_arm(lambda held: held.n_claim_unchecked),
        "dropped": by_arm(lambda held: held.n_claims_dropped),
        "web_skipped": by_arm(lambda held: held.n_web_skipped),
        "web_unstored": by_arm(lambda held: held.n_web_unstored),
        "web_lost": by_arm(lambda held: held.n_web_lost),
        "web_replayed": by_arm(lambda held: held.n_web_replayed),
        "maps_dropped": by_arm(lambda held: held.n_maps_dropped),
    }


def _unit_counts(measure: JudgedMeasure, arm: Callable[[str], str]) -> dict[str, Any]:
    """A unit dimension's rate's dimension, and its arms' units scored and cells a unit's failure lost, by arm label,
    each where any arm has one."""
    return {
        "unit_dim": measure.unit_dim,
        "higher_is_better": measure.higher_is_better,
        "units": _counted_by_arm(measure, arm, lambda held: held.n_units),
        "lost": _counted_by_arm(measure, arm, lambda held: held.n_unit_lost),
    }


def _pass_rule_sentence(rule: PassRule) -> str:
    """How a trial on an aspect passes, in one plain sentence built from its pass rule: goal checks summed up, every
    other check named as the rule names it (``PassRule.named_checks``)."""
    judged = "every judged dimension, guardrails aside," if rule.boundary else "every judged dimension"
    goals = "every goal check passed"
    if rule.declared:
        judged, goals = "each judged dimension its pass declares", "each goal check its pass declares passed"
    held = [
        "its candidate did not fail",
        *([goals] if "goal_checks" in rule.criteria else []),
        *rule.named_checks,
        *([f"{judged} scored at least {rule.threshold} of 5"] if rule.dimensions else []),
    ]
    if len(held) == 1:
        return "A trial passes when its candidate did not fail: nothing else checks or judges it."
    return f"A trial passes when {', '.join(held[:-1])} and {held[-1]}."


def _aa_check(checks: Sequence[Check], reading: str, arm: str) -> Check | None:
    """The A/A check covering a contrast: of the checks of the rig on its reading that speak for its arm, the one that
    says most against the contrast, or None where no arm was set up again.

    Two checks cover a candidate's contrast where the control and the candidate were each set up again in its launch
    group, and the control's may be quiet while the candidate's own separated. So the rule is fixed, never the order
    the checks were listed in: a separated check (``not_met``, ``identical_arms_separated``) wins over any other, since
    one set-up moving the reading is enough to say the setup alone moves it that far; then ``met``, which shows the rig
    held; then ``undecided``; then any other (``insufficient``, ``not available``). Within a rank, the first listed.

    :param checks: The aspect's checks of the rig.
    :param reading: The contrast's reading, as a check names one.
    :param arm: The contrast's arm, by variant key.
    :return: The check, or None.
    """
    covering = [check for check in checks if check.reading == reading and arm in check.covers_arms]
    return min(covering, key=_says_against, default=None)


def _says_against(check: Check) -> int:
    """A covering check's rank, least first: separated, then met, then undecided, then the rest (:func:`_aa_check`)."""
    if check.result == "not_met" and check.reason == "identical_arms_separated":
        return 0
    return {"met": 1, "undecided": 2}.get(check.result, 3)


def _set_aside_by(aa: Check | None, comparison: FamilyComparison) -> StateOf | None:
    """A covered ``improved`` contrast's state where its A/A check separated: set aside, for the setup alone moved the
    reading that far. Any other contrast, and every contrast beside a quiet check, is counted (None).

    :param aa: The A/A check covering the contrast, or None.
    :param comparison: The contrast.
    :return: The set-aside state, or None.
    """
    if aa is None or comparison.verdict != "improved":
        return None
    if aa.result != "not_met" or aa.reason != "identical_arms_separated":
        return None
    return StateOf(state="set_aside", reason="identical_arms_separated")


def _level(level: float | None) -> str | None:
    """An interval level as the family's disclosure spells it, ``99.69%``; None where none was read."""
    return None if level is None else f"{format_number(100 * level)}%"


def _loss(strata: Sequence[Stratum], dimension: str, control: str | None) -> dict[tuple[str, str], float]:
    """Where the candidates lose most on ``dimension``: each stratum's cases times every candidate's drop below the
    control there, by ``(aspect, stratum)``. An ordering of the examples, never a figure the input reports."""
    loss: dict[tuple[str, str], float] = {}
    for stratum in strata:
        held = stratum.per_arm.get(control or "", {}).get(dimension)
        if held is None or held.mean is None:
            continue
        control_mean = held.mean
        means = [
            figures[dimension].mean
            for arm, figures in stratum.per_arm.items()
            if arm != control and dimension in figures
        ]
        drops = [max(0.0, control_mean - mean) for mean in means if mean is not None]
        loss[stratum.aspect or "", stratum.id] = (stratum.n_cases or 0) * sum(drops)
    return loss


def _unescaped(text: str) -> str:
    """``text`` with the JSON escapes a transcript carries read as the characters they stand for, so an example reads
    as the reply did: ``\\u2014`` as a dash, ``\\n`` as a new line. A lone surrogate is left as written."""

    def one(match: re.Match[str]) -> str:
        decoded: str = json.loads(f'"{match.group(0)}"')
        return match.group(0) if any(0xD800 <= ord(char) <= 0xDFFF for char in decoded) else decoded

    return _ESCAPE.sub(one, text)


def _asked_unescaped(text: str) -> str:
    """What a case asked with the escapes in its own words read (:func:`_unescaped`), and any JSON in it as written: an
    escape there is the JSON's own, and read early it breaks the JSON and turns a line of a string into a heading."""
    return "".join(part.text if part.json else _unescaped(part.text) for part in asked_parts(text))


def _distinct_cases_first[T: tuple[AnalysisContextBundle, TrialRow]](held: Sequence[T]) -> list[T]:
    """One slice's failed trials, in order, each case's first before any case's second."""
    seen: set[str] = set()
    first: list[T] = []
    again: list[T] = []
    for item in held:
        case = item[1].case_id
        (again if case in seen else first).append(item)
        seen.add(case)
    return first + again


def _quoted_span(text: str, reason: str | None) -> tuple[int, int] | None:
    """Where in ``text`` the longest passage ``reason`` quotes sits, read with quotation marks, apostrophes and case
    folded; None where it quotes none the text holds."""
    if not reason:
        return None
    folded = text.translate(_FOLDED)
    lowered = folded.lower()
    haystack = lowered if len(lowered) == len(text) else folded
    passages = (match.group(1).translate(_FOLDED).strip(_QUOTE_TRIM) for match in _QUOTED.finditer(reason))
    for passage in sorted(passages, key=len, reverse=True):
        if len(passage) < _QUOTE_FLOOR:
            break
        needle = passage.lower() if haystack is lowered else passage
        at = haystack.find(needle)
        if at >= 0:
            return at, at + len(needle)
    return None


def _failure_excerpt(text: str, reason: str | None, chars: int) -> str:
    """At most ``chars`` of what the judge read, around the failure: centred on the longest passage the reason quotes
    that the text holds, else the text's end, where the reply ends; each cut end marked."""
    if len(text) <= chars:
        return text
    width = chars - 2 * len(_CUT)
    span = _quoted_span(text, reason)
    if span is None:
        start = len(text) - (chars - len(_CUT))
        return _CUT + text[start:]
    low, high = span
    start = low if high - low > width else max(0, min((low + high - width) // 2, len(text) - width))
    end = min(len(text), start + width)
    return (_CUT if start > 0 else "") + text[start:end] + (_CUT if end < len(text) else "")


def _in_example_pool(trial: TrialRow, primary: str | None) -> bool:
    """Whether a trial is in the pool the examples are kept from: a nought on the primary judged dimension where there
    is one, else a failed trial. A trial a check failed, or another dimension, is in it only with no primary."""
    if primary is not None:
        return trial.judged.get(primary) == 0
    return trial.state == "failed"


def _started(text: str, chars: int) -> str:
    """At most ``chars`` of a text from its start, the cut end marked."""
    return text if len(text) <= chars else text[: chars - len(_CUT)] + _CUT


def _reason(trial: TrialRow, primary: str | None, aspect: AnalysisContextBundle) -> str | None:
    """Why a shown trial failed: the judge's reason on the primary dimension, else the checks it failed, each as its
    aspect's catalog names it (a trial holds the check's measure key), else its error."""
    if primary is not None:
        return next((judged.reason.strip() or None for judged in trial.judge if judged.dim == primary), None)
    if trial.failed_checks:
        return "; ".join(aspect.catalog_name(check.name) for check in trial.failed_checks)
    return trial.error_words


def _reasons(trial: TrialRow) -> dict[str, str] | None:
    """Each judged dimension's reason on a shown trial, by dimension as a trial names it (:func:`trial_dimension`) in
    the order the judge gave them, each whole as the bundle capped it; None where no dimension gave one."""
    held = {trial_dimension(judged.dim): reason for judged in trial.judge if (reason := judged.reason.strip())}
    return held or None


def _run_arms(aspect: AnalysisContextBundle) -> dict[str, str]:
    """Each run the aspect's design placed, and the variant key of the arm it ran."""
    design = aspect.design
    placed = [design.control_arm, *design.contrasts] if design.control_arm is not None else list(design.contrasts)
    return {run: arm.variant_key for arm in placed for run in arm.run_ids}


def _confounds_named(aspect: AnalysisContextBundle) -> Iterable[str]:
    """Every confound the aspect names on its readings: its apparatus confounds, its levers' and its design's, and
    its contrasts'. The catalog's other entries explain confounds nothing here reads."""
    yield from (confound.dimension for confound in aspect.apparatus_confounds)
    for lever in aspect.coverage:
        yield from (confound.dimension for confound in lever.confounded_by)
    design = aspect.design
    for arm in [design.control_arm, *design.contrasts]:
        if arm is not None:
            yield from (confound.dimension for confound in arm.mechanism_confounds)
    for family in aspect.multiple_comparisons.families:
        for comparison in family.comparisons:
            yield from (confound.dimension for confound in comparison.mechanism_confounds)


def _pricing(held: ArmPricing | None) -> Pricing | None:
    """An arm's pricing as the bundle's census read it, copied into the report input; None where it read none."""
    if held is None:
        return None
    return Pricing(
        sources=held.sources,
        providers=held.providers,
        providers_in_part=held.providers_in_part,
        tool_providers=held.tool_providers,
        calls=held.calls,
        priced_calls=held.priced_calls,
    )
