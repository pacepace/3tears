"""Build a campaign's page: the decision first, then what code read across its aspects, how the campaign was set up,
then one fold per aspect.

Code reports, the writer recommends, a person decides, and the page keeps the three apart. This page is code's: the
writer's report is a report document, which its own page draws (:mod:`threetears.evals.analysis.report.doc_page`).
The first screen is the decision, and says what the page is, never what it lacks. Under the title, for every kind:
**the question**, or with none asked of a page comparing arms that it is an exploratory comparison
(:mod:`.provenance`); then, on every page, **the lead**: one sentence per candidate on the first measure the aspect's
design lists in its graders' order, the one an eval's question asks and its printed line leads on; with no order
listed, on the question's measure, the aspect's pass rate, or with no question asked on the classifier's accuracy; never
on a reading every arm ties on, which is not named there either: the lead is the campaign's most important conclusion,
and where nothing separates the arms it says so plainly; for one arm measured, its pass rate with the count it is
computed over; so a guardrail's warning sits beside the lead and never in its place; where the campaign's report is,
where it has one: the report document it is stored as, or the analysis this version no longer reads or a retired writer
wrote (:mod:`.answer_blocks`); then **what warns**, one line per arm for the bars it misses, the floors it breaks and
the guardrails it is not shown safe on (:mod:`.warnings`), and each report-wide caveat once (:mod:`.provenance`); then
the person's call, once one is recorded.

Then, under **Scorecard**, code's readings by the campaign's kind (:mod:`.scorecard`), the figures across aspects
(:mod:`.aggregate`), how deep each arm ran (:mod:`.depth_blocks`) and every kind's bars; then **Design &
provenance**; then one closed fold per aspect: the aspect's own page as
:func:`~threetears.evals.analysis.report.build.build_code_only_report` built it, which the serializers lay out in the
fold without its title, its question, its broken floors or its verdict line, and without what the campaign states
once for every aspect (:func:`~.provenance.for_the_campaign`).

Every arm is named by its label, never by its role; every line code writes is held to
:mod:`~threetears.evals.analysis.style`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from functools import partial

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.bundle.trials import holds_a_check, pass_count
from threetears.evals.analysis.campaign_readings import AspectReading, CampaignReadings
from threetears.evals.analysis.campaign_title import arms_line, title_arm_names
from threetears.evals.analysis.depth_reading import PAIRING_METHOD
from threetears.evals.analysis.planned_arms import awaited_arms_words
from threetears.evals.analysis.report.campaign.aggregate import aggregate_blocks
from threetears.evals.analysis.report.campaign.also_graded import also_graded_blocks
from threetears.evals.analysis.report.campaign.depth_blocks import depth_blocks, depth_provenance_blocks
from threetears.evals.analysis.report.campaign.answer_blocks import (
    NO_LONGER_READS,
    call_blocks,
    decision_blocks,
    unread_analysis_blocks,
)
from threetears.evals.analysis.report.campaign.common import ANSWERED_WORDS, rate_words
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.report.campaign.provenance import (
    caveat_blocks,
    for_the_campaign,
    luck_blocks,
    provenance_blocks,
    question_blocks,
)
from threetears.evals.analysis.report.campaign.scorecard import (
    ASK_AGAIN,
    MARGIN_UNCLEAR,
    aspect_shows,
    bar_blocks,
    change_size,
    frontier_blocks,
    measure_blocks,
    marked_lead,
    measured_figure,
    next_steps,
    pair_blocks,
    pair_lucks,
    pairs_words,
    reads_undecided,
    row_held,
    row_luck,
    row_figures,
    pairs_past_plan,
    row_past_plan,
    row_sentence,
    settle_blocks,
    table_blocks,
)
from threetears.evals.analysis.report.campaign.warnings import (
    answer_split_warnings,
    bar_warnings,
    floor_warnings,
    guardrail_warnings,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import ChangeLuck
from threetears.evals.analysis.report.model import (
    CampaignAspectFold,
    CampaignReport,
    DisclosureBlock,
    Report,
    ReportBlock,
    Verdict,
)
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import Aspect, CampaignArm, CampaignCall
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.analysis.report.blocks import TableBlock, bare_columns
from threetears.evals.analysis.report.aspect.contrasts import (
    aspect_verdict,
    contrast_advice,
    contrast_evidence,
    contrast_lead,
)
from threetears.evals.analysis.report.aspect.common import case_namer
from threetears.evals.analysis.report.verdict import (
    answered_sentences,
    graded_contrast,
    led_sentences,
    VerdictLine,
    advised_verdicts,
    arms_tie_on_pass_rate,
    unfinished_line,
    ungraded_sentence,
    ungraded_sentences,
)
from threetears.evals.analysis.report.words import heading_case
from threetears.evals.analysis.style import EVIDENCE_TERM, LUCK_TERM, UNDECIDED_TERM, as_sentence
from threetears.evals.analysis.completeness import bundle_has_no_verdict, unplaced_runs_said
from threetears.evals.analysis.report_input import DispositionRead

__all__ = ["build_campaign_report"]


def build_campaign_report(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    aspect_reports: Mapping[str, Report],
    *,
    call: CampaignCall | None = None,
    unread_analysis_id: str | None = None,
    unread_report_doc_id: str | None = None,
    unread_line: str = NO_LONGER_READS,
    arms: Sequence[CampaignArm] | None = None,
    lead: Sequence[ReportBlock] | None = None,
    folds_alone: bool = False,
    dispositions: Mapping[str, DispositionRead] | None = None,
) -> CampaignReport:
    """Lay a campaign out as code's page: under the title the question, where its report is, what warns and the
    person's call; then the Scorecard, Design & provenance, then one fold per aspect.

    :param campaign: The campaign.
    :param readings: What code read off it (:func:`~threetears.evals.analysis.campaign_readings.campaign_readings`).
    :param aspect_reports: Each aspect's own page, keyed by its label: one per aspect, each built over the bundle its
        readings were read from (:func:`~threetears.evals.analysis.report.build.build_code_only_report`).
    :param call: The person's call; None while none is recorded.
    :param unread_analysis_id: The campaign's analysis this version no longer reads, which this code-only page stands in
        for: the first screen says so in the one regenerate line
        (:data:`~threetears.evals.analysis.report.campaign.answer_blocks.NO_LONGER_READS`), and the page names it
        (``CampaignReport.unread_analysis_id``); None for any other page.
    :param unread_report_doc_id: The report document, read by its id, this version no longer reads, which this
        code-only page stands in for: the first screen says so in the same line
        (:data:`~threetears.evals.analysis.report.campaign.answer_blocks.NO_LONGER_READS`); None for any other page.
    :param unread_line: What ``unread_analysis_id`` was, as its line says:
        :data:`~threetears.evals.analysis.report.campaign.answer_blocks.NO_LONGER_READS`, or the line of the retired
        writer that wrote it (:func:`~threetears.evals.analysis.report.campaign.answer_blocks.retired_generation`).
    :param arms: The campaign's arms as a reader reads them (``CampaignBundle.arms``: the control first, then the derived
        candidates), which the arms line under the heading names; None names the arms its readings label.
    :param lead: The page's answer where its caller states its own, in place of the lead code writes from the
        readings: the way a harness whose eval reads a figure of its own (a judge's preference, a promotion's
        reading) states its answer on the page, as its own blocks with their own tone. They replace code's lead
        block in place, in their order: on every campaign page that is directly after the question line (or the
        line saying the page is an exploratory comparison) and the arms line under it, before where the report is and
        what warns. Each is in
        the ``answer`` section. None for code's lead; an empty sequence is refused. Nothing else on the page changes
        with it.
    :param folds_alone: Whether the folds are laid out without the page's own blocks, as a report document's evidence
        record is (:func:`~.provenance.for_the_campaign`, ``alone``): each fold then keeps its judge's calibration
        line, which the page's own Design & provenance would otherwise state once.
    :param dispositions: What was decided about each arm, by variant key, each read against the evidence the page
        reads (runs joined since, and whether its fingerprint moved), which the page's decisions table prints beside
        every arm; None or empty prints no such table.
    :return: The page, ``basis="code_only"``.
    :raises RefusedInput: An aspect has no page, a page is keyed by a label the campaign does not hold, the readings
        are of another campaign, or a given lead is empty or holds a block outside the ``answer`` section.
    """
    return build_campaign_report_in_aspect_forms(
        campaign,
        readings,
        aspect_reports,
        call=call,
        unread_analysis_id=unread_analysis_id,
        unread_report_doc_id=unread_report_doc_id,
        unread_line=unread_line,
        arms=arms,
        lead=lead,
        folds_alone=folds_alone,
        aspect_forms={},
        dispositions=dispositions,
    )


def build_campaign_report_in_aspect_forms(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    aspect_reports: Mapping[str, Report],
    *,
    call: CampaignCall | None = None,
    unread_analysis_id: str | None = None,
    unread_report_doc_id: str | None = None,
    unread_line: str = NO_LONGER_READS,
    arms: Sequence[CampaignArm] | None = None,
    lead: Sequence[ReportBlock] | None = None,
    folds_alone: bool = False,
    aspect_forms: Mapping[str, PageForms],
    dispositions: Mapping[str, DispositionRead] | None = None,
) -> CampaignReport:
    """A campaign's code-only page (:func:`build_campaign_report`), its lead reading each aspect's figures in the
    forms that aspect's own page was built in: the engine's route for a caller that built those pages in forms it
    handed in (:func:`~threetears.evals.analysis.report.build.build_code_only_report_in_forms`). Not exported: the
    forms are the engine's own.

    :param campaign: The campaign.
    :param readings: What code read off it, as :func:`build_campaign_report` reads them.
    :param aspect_reports: Each aspect's own page, keyed by its label, as :func:`build_campaign_report` reads them.
    :param call: As :func:`build_campaign_report` reads it.
    :param unread_analysis_id: As :func:`build_campaign_report` reads it.
    :param unread_report_doc_id: As :func:`build_campaign_report` reads it.
    :param unread_line: As :func:`build_campaign_report` reads it.
    :param arms: As :func:`build_campaign_report` reads them.
    :param lead: As :func:`build_campaign_report` reads it.
    :param folds_alone: As :func:`build_campaign_report` reads it.
    :param dispositions: As :func:`build_campaign_report` reads them.
    :param aspect_forms: The forms each aspect's own page was built in, by its label
        (:meth:`~threetears.evals.analysis.report.forms.PageForms.of_bundle`), which the lead's figures read as that
        page's verdict line does; an aspect left out has its forms built here, from its page's bundle. They stay the
        aspects' own: the page's own figures read the campaign's forms.
    :return: The page, ``basis="code_only"``.
    :raises RefusedInput: As :func:`build_campaign_report` refuses.
    """
    reports = _checked_reports(campaign, readings, aspect_reports)
    if lead is not None:
        _check_lead(lead)
    kind = readings.kind
    bundles = [reports[aspect.label].bundle for aspect in campaign.aspects]
    names = AspectNames.of(bundles, campaign=campaign.name or None)
    # Every figure the page states is decided once, by its measure, before any part is laid out.
    forms = PageForms.of_campaign(readings, reports)
    leading = (
        _lead_blocks(campaign, readings, reports, names=names, forms=forms, aspect_forms=aspect_forms)
        if lead is None
        else lead
    )
    # The first screen is the decision: the question, what the page compares, the lead, then where the campaign's
    # report is where it has one, then what warns, one line per arm, and each report-wide caveat once.
    blocks: list[ReportBlock] = [
        *question_blocks(campaign, compares=kind != "measurement"),
        *_arms_blocks(campaign, readings, arms, bundles),
        # An aspect with a run that did not finish has no verdict to lead with: what stopped it opens the page, before
        # code's lead on the aspects that finished and before a caller's own lead.
        *_stopped_blocks(campaign, readings, reports, names=names),
        *leading,
        *_unplaced_blocks(campaign, reports, names=names),
        *luck_blocks(
            bundles,
            names=names,
            section="answer",
            pairs=pair_lucks(readings, reports),
            rowed=any(
                row_luck(row, reports[row.aspect].bundle, readings.control) is not None for row in readings.readings
            ),
            led=" ".join(block.text for block in leading if isinstance(block, DisclosureBlock)),
            in_parts={split.aspect for split in readings.answer_splits},
        ),
        *unread_analysis_blocks(unread_analysis_id, unread_report_doc_id, line=unread_line),
        *bar_warnings(readings, names=names),
        *floor_warnings(readings, names=names, forms=forms),
        *guardrail_warnings(campaign, readings, reports, names=names, forms=forms),
        *answer_split_warnings(readings, names=names),
        *_awaited_arm_warnings(campaign, readings),
        *caveat_blocks(bundles, section="warnings", names=names),
    ]
    if kind == "change":
        blocks += table_blocks(campaign, readings, reports, names=names, forms=forms)
        blocks += settle_blocks(campaign, readings, reports, names=names, forms=forms)
    elif kind == "choice":
        blocks += pair_blocks(campaign, readings, reports, names=names, forms=forms)
        blocks += frontier_blocks(campaign, readings, reports, names=names)
    else:
        blocks += measure_blocks(campaign, readings, reports, names=names, forms=forms)
    blocks += aggregate_blocks(campaign, readings, reports, forms=forms)
    blocks += also_graded_blocks(bundles, readings.arm_labels(), names=names, forms=forms)
    blocks += depth_blocks(campaign, readings, reports, names=names, forms=forms)
    blocks += bar_blocks(readings, reports, names=names, forms=forms)
    blocks += call_blocks(campaign, readings, call, names=names, reports=reports, forms=forms)
    blocks += decision_blocks(campaign, readings, call, dispositions or {})
    # Design & provenance: the design and when each criterion was set, then what depth says once. What each check's
    # name stands for is the glossary's (``CampaignReport.glossary``).
    blocks += provenance_blocks(bundles, readings.arm_labels(), names=names, forms=forms)
    blocks += depth_provenance_blocks(readings)
    folds = [
        CampaignAspectFold(
            aspect=aspect.label,
            name=_fold_heading(aspect, names, _title(campaign)),
            shows=aspect_shows(
                readings,
                aspect.label,
                bundle=reports[aspect.label].bundle,
                # A change whose arms tie on the pass rate shows what its verdict line decides, as the lead does.
                line=(
                    _aspect_line(aspect, readings, reports[aspect.label], aspect_forms)
                    if arms_tie_on_pass_rate(reports[aspect.label].bundle)
                    else None
                ),
            ),
            # What the campaign states once for every aspect, its fold does not say again.
            report=for_the_campaign(reports[aspect.label], alone=folds_alone),
        )
        for aspect in campaign.aspects
    ]
    if readings.readings or readings.pairs:
        blocks.append(DisclosureBlock(section="methods", source="comparisons", text=PAIRING_METHOD))
    # Each table's cells were decided by their measures' sets as their builders made them, so no column rule respells
    # them: each rate and money cell is recorded as it prints.
    blocks = [
        block.model_copy(update={"rows": forms.recorded(block.rows, bare=bare_columns(block.columns))})
        if isinstance(block, TableBlock)
        else block
        for block in blocks
    ]
    return CampaignReport(
        basis="code_only",
        title=_title(campaign),
        campaign_id=campaign.id,
        campaign_name=campaign.name or None,
        scope_id=campaign.scope_id,
        blocks=blocks,
        aspects=folds,
        readings=readings,
        call=call,
        unread_analysis_id=unread_analysis_id,
    )


def _stopped_blocks(
    campaign: EvalCampaign, readings: CampaignReadings, reports: Mapping[str, Report], *, names: AspectNames
) -> list[ReportBlock]:
    """What opens the page in place of a verdict where an unfinished run leaves an aspect with none: for each such aspect, the
    line its own page opens with (:func:`~threetears.evals.analysis.report.verdict.unfinished_line`, or the failed
    setup's), named by its aspect where the campaign reads several. Whether an aspect has a verdict to lead with is the
    one decision every surface asks (:func:`~threetears.evals.analysis.completeness.bundle_has_no_verdict`). Empty
    where every run of every aspect completed, or the campaign judges some version on each."""
    several = len(campaign.aspects) > 1
    labels = readings.arm_labels()
    said: list[str] = []
    for aspect in campaign.aspects:
        report = reports[aspect.label]
        if not bundle_has_no_verdict(report.bundle):
            continue
        opened = next(
            (
                block.text
                for block in report.blocks
                if isinstance(block, DisclosureBlock) and block.section == "header" and block.source == "verdict"
            ),
            None,
        )
        if opened is None:
            line = unfinished_line(report.bundle, lambda key: labels.get(key, key))
            opened = line.text if line is not None else ""
        said.append(f"On {names(aspect.label)}: {opened}" if several else opened)
    if not said:
        return []
    tone = DisclosureBlock.verdict_tone("unfinished")
    return [DisclosureBlock(section="answer", source="verdict", text=" ".join(said), tone=tone)]


def _unplaced_blocks(campaign: EvalCampaign, reports: Mapping[str, Report], *, names: AspectNames) -> list[ReportBlock]:
    """What is said, under the lead, of an unfinished run whose version holds no result yet on an aspect the campaign judges
    the others on: no reading names it (:func:`~threetears.evals.analysis.completeness.unplaced_runs_said`)."""
    said = [
        f"On {names(aspect.label)}: {one}" if len(campaign.aspects) > 1 else one
        for aspect in campaign.aspects
        if not bundle_has_no_verdict(reports[aspect.label].bundle)
        for one in unplaced_runs_said(reports[aspect.label].bundle)
    ]
    return [DisclosureBlock(section="answer", source="arms", text=" ".join(said))] if said else []


def _lead_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    reports: Mapping[str, Report],
    *,
    names: AspectNames,
    forms: PageForms,
    aspect_forms: Mapping[str, PageForms],
) -> list[ReportBlock]:
    """The page's lead, its verdict line, on every page where its caller states no answer of its own: one sentence
    per candidate on each aspect in the campaign's order, naming the reading and both arms; for one arm measured, the arm's pass rate with its count. Never a cost reading, and never a
    guardrail's, whose warning follows it.

    Where the aspect's design lists its graders' measures (``AspectDesign.measure_order``, which an eval files in the
    order it lists its graders), the lead is the first of them a contrast tested that is no cost, in the aspect page's
    own words (``Accuracy: the evidence leaves v2 and v1 undecided, a lead.``,
    :func:`~threetears.evals.analysis.report.verdict.led_sentences`): the measure an eval's printed line leads on, and the
    one its question asks, where it asks one. Where it lists none, the lead is the classifier's accuracy where the
    aspect reads one and no question is asked of it; else the question's measure, the aspect's pass rate (``Pass rate:
    v2 against v1 shown better.``), or with no question the pass rate as every grader's reading together.

    The lead is the campaign's most important conclusion, so a reading every arm ties on (the same count of the same
    graded trials) is never the lead and is not named in it, declared or exploratory; saying so is true but obvious. A
    grader's measure or check they tie on (:func:`~threetears.evals.analysis.report.verdict.arms_tie_on`) is passed over
    for the next one listed. Where they tie on the pass rate
    (:func:`~threetears.evals.analysis.report.verdict.arms_tie_on_pass_rate`), the aspect's own verdict line leads, on
    the first reading that does separate the arms (``Reply cites policy check: Bad shown worse than C.``), or where none does
    on the plain conclusion that the evidence leaves them undecided, never listing what was compared; a choice,
    which reads its arms on the pass rate alone, leads on that plain conclusion (``The evidence leaves C,
    R-ground and Bad undecided.``). The tied rows and pairs stay in the scorecard as data. Each aspect's advice
    opens its sentence of the lead (``Advice: switch to v2.``; on a page of several, ``Advice on billing: switch to
    v2.``), at its own family's bar, read off the reading fixed in advance whatever the lead passes over
    (:func:`~threetears.evals.analysis.report.verdict.advised_verdicts`). A reading
    the question does not ask is marked a lead, unless the campaign asks none, which its first line says once
    (``Exploratory comparison.``). A choice leads on each aspect's pairs. One arm measured leads on its pass rate, as
    its count (``reply passed 40 of 40 trials on 20 cases.``), its percent and interval in the scorecard under it. An aspect with none of these says what its fold heads it with. The tone is decided where every aspect
    is asked a question, else open."""
    bundles = [reports[aspect.label].bundle for aspect in campaign.aspects]
    rule = "declared" if bundles and all(bundle.question_declared for bundle in bundles) else "exploratory"
    tone = DisclosureBlock.verdict_tone(rule)
    several = len(campaign.aspects) > 1
    asked = bool(campaign.question.strip())
    sentences: list[str] = []
    # Each decision the lead says, word for word, which the page sets in bold; the figures after it stay regular.
    decisions: list[str] = []
    # Whether a decision the lead says leaves arms undecided, read off each decision's own reading; and whether one
    # leaves a contrast the bet read undecided, whose words grade its evidence.
    undecided = False
    graded_lead = False
    # Whether a decision is said by how often luck alone would do it, a word the lead links before "undecided".
    by_luck = False
    # The rows said, for what to do about those left open, which follows them all; and whether one's plan is spent.
    lucks = pair_lucks(readings, reports)
    stated: list[tuple[AspectReading, ChangeLuck | None, AnalysisContextBundle, str]] = []
    spent = False
    for aspect in campaign.aspects:
        on = f" on {names(aspect.label)}" if several else ""
        report = reports[aspect.label]
        # Whether the lead has said how many trials each arm answered where nothing graded can fail one.
        answered_said = False
        if bundle_has_no_verdict(report.bundle):
            # No version is judged beside a run that did not finish: the page opened on what stopped it
            # (``_stopped_blocks``).
            continue
        order = aspect.design.measure_order if aspect.design is not None else []
        # The aspect's own verdict line's sentence, as its page and the quick print say it (verdict.py), in the forms
        # its page was built in.
        figures = contrast_evidence(report.bundle, forms=aspect_forms.get(aspect.label))
        led_undecided: list[bool] = []
        led_graded: list[bool] = []
        led_luck: list[bool] = []

        def evidence(
            verdict: Verdict,
            figures: Callable[[Verdict], str | None] = figures,
            bundle: AnalysisContextBundle = report.bundle,
        ) -> str | None:
            # Each led contrast's own reading says whether its sentence leaves the arms undecided; one the bet read
            # says where the arm stands and grades its evidence instead.
            graded = verdict.outcome == "not_separated" and graded_contrast(bundle, verdict)
            led_undecided.append(verdict.outcome == "not_separated" and not graded)
            led_graded.append(graded)
            led_luck.append(verdict.luck is not None and not graded)
            return figures(verdict)

        # What to do first, as the aspect's own page and the print say it, read off the reading fixed in advance
        # whatever the lead below passes over as tied; on a page of several aspects, each naming its own.
        if fixed := advised_verdicts(report.bundle, report.verdicts, order):
            advised = contrast_advice(report.bundle, forms=aspect_forms.get(aspect.label), on=on)(fixed)
            sentences += [advised.said] if advised is not None else []
        led_as = partial(
            led_sentences,
            report.bundle,
            report.verdicts,
            order,
            asked=asked,
            on=on,
            words=contrast_lead(report.bundle, forms=aspect_forms.get(aspect.label)),
        )
        if led := led_as(evidence=evidence):
            undecided = undecided or any(led_undecided)
            graded_lead = graded_lead or any(led_graded)
            by_luck = by_luck or any(led_luck)
            sentences += led
            decisions += [decision.removesuffix(".") for decision in led_as()]
        elif (
            not holds_a_check(report.bundle)
            and not readings.on_aspect(aspect.label)
            and not any(pair.aspect == aspect.label for pair in readings.pairs)
        ):
            # Nothing the aspect grades can fail a trial and no row compares how often the arms answered, so it has no
            # rate to lead on: its own verdict line, as its page and the quick print say it, nothing decided, so
            # nothing set in bold.
            line = _aspect_line(aspect, readings, report, aspect_forms)
            undecided = undecided or line.undecided
            said = as_sentence(line.lead or line.text)
            answered_said = True
            sentences.append(f"On {names(aspect.label)}: {said}" if several else said)
            if not line.lead:
                # The whole line says the trials nothing graded already.
                continue
        elif (tied := arms_tie_on_pass_rate(report.bundle)) and readings.kind == "choice":
            # Every arm passed the same count of the same trials, so no pair on the pass rate can separate them, and a
            # choice reads its arms on nothing else: the lead says there is no clear difference between them, once, as the
            # aspect's fold says it, never each tied pair.
            undecided = True
            plain = aspect_shows(readings, aspect.label, bundle=report.bundle)
            decision = f"On {names(aspect.label)}, {plain}" if several else as_sentence(plain)
            spent = spent or pairs_past_plan(report.bundle) is not None
            sentences.append(f"{decision}.")
            decisions.append(decision)
        elif tied:
            # The pass rate cannot lead: the aspect's own verdict line does, as its page and the quick print say it,
            # on the first reading that separates the arms, or plainly that none does.
            line = _aspect_line(aspect, readings, report, aspect_forms)
            undecided = undecided or line.undecided
            graded_lead = graded_lead or line.graded
            by_luck = by_luck or line.by_luck
            opened = f"On {names(aspect.label)}: " if several else ""
            sentences.append(f"{opened}{as_sentence(line.lead)}")
            decisions += [
                as_sentence(decision) if index == 0 else decision for index, decision in enumerate(line.decisions)
            ]
        elif rows := readings.on_aspect(aspect.label):
            undecided = undecided or reads_undecided(readings, aspect.label)
            # Where nothing graded can fail a trial, the row is the share answered and is named so.
            words = rate_words([report.bundle])
            answered_said = words is ANSWERED_WORDS
            for row in rows:
                luck = row_luck(row, report.bundle, readings.control)
                held = row_held(row, report.bundle, readings.control)
                past_plan = row_past_plan(row, report.bundle, readings.control)
                said = row_sentence(
                    row,
                    readings.control_label,
                    luck=luck,
                    size=change_size(row, forms),
                    held=held,
                    margin="" if row.margin is None else forms.declared(row.margin).text,
                    spent=past_plan,
                )
                spent = spent or past_plan is not None
                stated.append((row, luck, report.bundle, on))
                by_luck = by_luck or luck is not None
                decision = f"{words.heading}{on}: {said}{marked_lead(row, luck) if asked else ''}"
                # The decision is what the page sets in bold; the figure it is read from follows it, regular.
                against = f"; {MARGIN_UNCLEAR}" if row.reading == "unclear" and row.margin is not None else ""
                # One the margin decides says its luck in a sentence of its own.
                if luck is None or row.reading == "within_margin":
                    closed = f"{decision}{against if luck is not None else ''}."
                else:
                    held_open = luck.unknown_said(row.arm_label, readings.control_label)
                    if luck.undecided and row.reading == "unclear":
                        closed = f"{decision}: {held_open}{against}."
                    else:
                        chance = "" if luck.silent else f": {luck.alone[0].lower()}{luck.alone[1:].removesuffix('.')}"
                        closed = f"{decision}{chance}{against}."
                        closed += f" {held_open}." if held_open else ""
                figures_said = row_figures(
                    row,
                    readings.control_label,
                    forms=forms,
                    words=words,
                    luck=luck,
                    brief=several and (luck is not None or held is not None),
                    bundle=report.bundle,
                    control_key=readings.control,
                )
                sentences.append(f"{closed} {figures_said}".rstrip())
                decisions.append(decision)
        elif paired := pairs_words(readings, aspect.label, report.bundle):
            undecided = undecided or reads_undecided(readings, aspect.label)
            by_luck = by_luck or aspect.label in lucks
            spent = spent or pairs_past_plan(report.bundle) is not None
            # An arm's label is a name, printed as given, even where it opens the sentence; the undecided reading's
            # own words open with a capital, as a sentence does (:func:`as_sentence`).
            decision = f"On {names(aspect.label)}, {paired}" if several else as_sentence(paired)
            sentences.append(f"{decision}.")
            decisions.append(decision)
        elif measured := _measured_lead(aspect, readings, report.bundle):
            # One arm measured: its count, a figure, nothing decided, so nothing is set in bold; the cases nothing
            # graded after it, as the quick print says them.
            prefix = f"On {names(aspect.label)}, " if several else ""
            sentences += [f"{prefix}{said}.{after}" for said, after in measured]
            continue
        else:
            undecided = undecided or reads_undecided(readings, aspect.label)
            decision = f"On {names(aspect.label)}, {aspect_shows(readings, aspect.label, bundle=report.bundle)}"
            sentences.append(f"{decision}.")
            decisions.append(decision)
        # Every count above is over the graded trials: an arm with trials nothing graded says so beside them, as the
        # quick print's comparison line does (one owner, :func:`~threetears.evals.analysis.report.verdict.passed_clause`).
        labels = readings.arm_labels()
        ahead = [
            (pair.ahead, pair.second if pair.ahead == pair.first else pair.first)
            for pair in readings.pairs
            if pair.aspect == aspect.label and pair.ahead is not None
        ]
        ungraded = ungraded_sentences(
            report.bundle, lambda key: labels.get(key, key), case_namer(report.bundle), ahead=ahead
        )
        if ungraded:
            sentences.append(ungraded.strip())
        # Where nothing graded can fail a trial, an arm that failed to answer some says how many it answered, so the
        # lead never reads as every case answered.
        if not answered_said and (answered := answered_sentences(report.bundle, lambda key: labels.get(key, key))):
            sentences.append(answered.strip())

    if not sentences:
        # Every aspect has a run that did not finish, so the page's opening is all there is to lead with.
        return []
    sentences += next_steps(stated, family_size=readings.family_size, forms=forms)
    if spent:
        sentences.append(ASK_AGAIN)
    text = " ".join(sentences)
    # The lead links the one definition of the word its decisions turn on, at its first use.
    term = LUCK_TERM if by_luck else UNDECIDED_TERM if undecided else EVIDENCE_TERM if graded_lead else None
    # Code's own decisions: bold falls away where a host's name would cut a code span, never refusing the page.
    emphasis = DisclosureBlock.code_emphasis(text, decisions)
    return [DisclosureBlock(section="answer", source="verdict", text=text, tone=tone, term=term, emphasis=emphasis)]


def _aspect_line(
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


def _check_lead(lead: Sequence[ReportBlock]) -> None:
    """Refuse a caller's lead that would not stand where code's does: empty, or with a block outside the answer.

    :raises RefusedInput: It is empty, or a block of it is in another section.
    """
    if not lead:
        raise RefusedInput(
            "the page's lead is given as no block at all",
            remedy="pass None for code's lead, or the blocks that state the caller's answer",
        )
    if stray := sorted({block.section for block in lead if block.section != "answer"}):
        raise RefusedInput(
            f"the page's lead holds a block in section(s) {', '.join(stray)}, not the answer",
            remedy='give each block of the lead section="answer", where code\'s lead stands',
        )


def _measured_lead(aspect: Aspect, readings: CampaignReadings, bundle: AnalysisContextBundle) -> list[tuple[str, str]]:
    """Each measured arm's pass count on an aspect (:func:`~.scorecard.measured_figure`), with the sentence naming
    the cases nothing graded after it (:func:`~threetears.evals.analysis.report.verdict.ungraded_sentence`): the
    figure every grader's reading makes together, as the aspect's printed line leads on its cases passed; none where
    no arm was measured there."""
    boards = {board.variant_key: board for board in bundle.scoreboard}
    namer = case_namer(bundle)
    return [
        (figure, ungraded_sentence(pass_count(bundle, boards[reading.arm]), namer))
        for reading in readings.measures
        # ``passed``: the trials' own pass rate, as the readings key it.
        if reading.aspect == aspect.label and reading.measure == "passed"
        if (figure := measured_figure(reading, bundle)) is not None
    ]


#: The heading of an aspect's fold where the aspect is called by the page's own name (one aspect, the quick path's).
_EVIDENCE_HEADING = "Evidence"


def _fold_heading(aspect: Aspect, names: AspectNames, title: str) -> str:
    """An aspect fold's heading: its full label, which a declared short name stands in for everywhere else; an
    engine-given label by the name the page calls the aspect; and a fold named as the page is, its evidence, so no
    heading prints twice. A heading is a label, so one in words opens on a capital (:func:`heading_case`)."""
    heading = aspect.label if aspect.short_name is not None else names(aspect.label)
    return _EVIDENCE_HEADING if heading == title else heading_case(heading)


def _title(campaign: EvalCampaign) -> str:
    """The page's heading: the campaign's name, which says what the campaign is; what it compares and on what is the
    line under it (:func:`_arms_blocks`), so the heading never stacks names."""
    return campaign.name or f"Campaign {campaign.id}"


def _arms_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    arms: Sequence[CampaignArm] | None,
    bundles: Sequence[AnalysisContextBundle],
) -> list[ReportBlock]:
    """The line under the heading (:func:`~threetears.evals.analysis.campaign_title.arms_line`): the arms, each by
    its name, and the aspects, each part the campaign's name does not already say; over ``arms`` where given (each as a
    title names it, a computed label spelled with the levers' names the aspects' ``bundles`` store), else over the arms
    the readings name, each by its label. Nothing where the name says it all."""
    aspects = [(aspect.label, aspect.short_name) for aspect in campaign.aspects]
    if arms is not None:
        # The first aspect's name for a lever two aspects name apart, as the campaign bundle reads them.
        declared: dict[str, str] = {}
        for bundle in bundles:
            for lever, name in bundle.lever_names.items():
                declared.setdefault(lever, name)
        control, candidates = title_arm_names(arms, given={arm.label for arm in campaign.arms}, declared=declared)
    else:
        control = [readings.control_label] if readings.control is not None else []
        candidates = [label for key, label in readings.arm_labels().items() if key != readings.control]
    line = arms_line(_title(campaign), control=control, candidates=candidates, aspects=aspects)
    return [DisclosureBlock(section="header", source="arms", text=line)] if line else []


def _awaited_arm_warnings(campaign: EvalCampaign, readings: CampaignReadings) -> list[ReportBlock]:
    """The arms declared before their runs that no run is on, and that some runs are on none, said once; nothing where
    each has one and every run is on one."""
    words = awaited_arms_words(campaign, readings.arm_labels())
    return [DisclosureBlock(section="warnings", source="arms", text=words)] if words is not None else []


def _checked_reports(
    campaign: EvalCampaign, readings: CampaignReadings, reports: Mapping[str, Report]
) -> dict[str, Report]:
    """Every aspect's page, refused unless there is exactly one per aspect and the readings are this campaign's."""
    if readings.campaign_id != campaign.id:
        raise RefusedInput(
            f"the readings are of campaign {readings.campaign_id}, not {campaign.id}",
            remedy="pass the readings read off this campaign, over its own aspects' bundles",
        )
    labels = [aspect.label for aspect in campaign.aspects]
    if missing := [label for label in labels if label not in reports]:
        raise RefusedInput(
            f"campaign {campaign.id} has no page for aspect(s) {', '.join(missing)}",
            remedy="pass one page per aspect, each built over that aspect's bundle and keyed by its label",
        )
    if stray := sorted(set(reports) - set(labels)):
        raise RefusedInput(
            f"campaign {campaign.id} holds no aspect labelled {', '.join(stray)}",
            remedy="key each page by the label of the aspect it reads",
        )
    return {label: reports[label] for label in labels}
