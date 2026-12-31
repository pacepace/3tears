"""The lines on a campaign's page that say what became of its analysis, and the person's call.

Code's page says what became of the campaign's report where it stands in for one: one line where the analysis it
stands in for is one this version no longer reads or a retired writer wrote (:func:`unread_analysis_blocks`,
:func:`retired_generation`). Otherwise the page says nothing of a report: it is code's page, and says what code read. Then **the person's call**, once one is recorded; a
call adopting an arm past a broken floor says which floor it overrides (:func:`call_blocks`). Then, once any arm has a
disposition recorded, **what was decided about each arm**, every arm in it (:func:`decision_blocks`).
"""

from __future__ import annotations

from collections.abc import Mapping

from threetears.evals.analysis.campaign_readings import CampaignReadings, FloorStatus
from threetears.evals.analysis.report.campaign.common import floor_of
from threetears.evals.analysis.report.campaign.names import AspectNames
from threetears.evals.analysis.floors import floor_statement
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.blocks import TableBlock, TableCell, TableColumn, table_row
from threetears.evals.analysis.report.model import DisclosureBlock, Report, ReportBlock
from threetears.evals.analysis.report_input import DispositionRead
from threetears.evals.analysis.style import code
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import CampaignCall, Floor, aware_instant, resolve_control_arm
from threetears.evals.kernel.metrics import goal_check_of
from threetears.evals.analysis.style import measure_name_of

__all__ = [
    "NO_LONGER_READS",
    "call_blocks",
    "decision_blocks",
    "retired_generation",
    "unread_analysis_blocks",
]

#: The one line every surface prints where the campaign's reported analysis is one this version no longer reads: a
#: report document that no longer validates, whose snapshot
#: is gone or no longer reads, or whose campaign no longer lays out over it. Worded once, here: the page's first screen
#: (the stand-in line below), ``ReportDocument.needs_regeneration`` and the analysis listing's ``needs_regeneration``
#: each print it byte for byte. It names the action bare: the HTML page sets a backticked word as code, which would
#: print it differently there.
NO_LONGER_READS = "written in a shape this version no longer reads; regenerate with analysis_generate"

#: The one line every surface prints where the campaign's reported analysis was written by a report writer this
#: package has retired, in place of :data:`NO_LONGER_READS`: worded once, here, and printed byte for byte by the page's
#: first screen, ``ReportDocument.needs_regeneration`` and the analysis listing's ``needs_regeneration``. ``{writer}``
#: names the writer (:func:`retired_generation`).
_RETIRED_GENERATION = (
    "written by a retired report writer ({writer}); regenerate with analysis_generate to read a report over it"
)

#: Each retired writer, by what it stored (``EvalAnalysis.basis``), as :func:`retired_generation` names it.
_RETIRED_WRITERS: dict[str, str] = {"memo": "the memo writer", "plan": "the report planner"}

#: The first screen's line on the code-only page that stands in for an analysis this version no longer reads;
#: ``{line}`` is :data:`NO_LONGER_READS` or the retired writer's line.
_UNREAD_ANALYSIS = "This campaign's analysis {analysis_id} was {line}."

#: The same line where the code-only page stands in for one report document read by its id.
_UNREAD_REPORT_DOC = "Report document {report_doc_id} was " + NO_LONGER_READS + "."


def retired_generation(basis: str) -> str | None:
    """The one line for an analysis a retired report writer wrote, naming the writer (worded once, beside
    :data:`NO_LONGER_READS`);
    None for one a writer this version reads.

    :param basis: What wrote the analysis (``EvalAnalysis.basis``).
    :return: The line, or None.
    """
    writer = _RETIRED_WRITERS.get(basis)
    return _RETIRED_GENERATION.format(writer=writer) if writer is not None else None


def unread_analysis_blocks(
    analysis_id: str | None, report_doc_id: str | None = None, *, line: str = NO_LONGER_READS
) -> list[ReportBlock]:
    """The one line saying what the code-only page stands in for is one this version no longer reads: the campaign's
    analysis, or a report document read by its id, each in its own words around :data:`NO_LONGER_READS`, or around
    the retired writer's line (:func:`retired_generation`) for an analysis a retired writer wrote; nothing for any
    other page.

    :param analysis_id: The analysis the code-only page stands in for, or None.
    :param report_doc_id: The report document it stands in for, read by its id, or None.
    :param line: What the analysis was: :data:`NO_LONGER_READS`, or the retired writer's line.
    :return: The line, or nothing.
    """
    if analysis_id is not None:
        text = _UNREAD_ANALYSIS.format(analysis_id=analysis_id, line=line)
    elif report_doc_id is not None:
        text = _UNREAD_REPORT_DOC.format(report_doc_id=report_doc_id)
    else:
        return []
    return [DisclosureBlock(section="answer", source="memo", text=text)]


def _floor_words(floor: Floor | None, status: FloorStatus, names: AspectNames, forms: PageForms) -> str:
    """A floor as the page says it, in its forms, naming its arm and its aspect: ``no pass rate drops by more than 10
    points on billing``."""
    if floor is None:
        return f"a floor on {names(status.aspect)}"
    said = floor_statement(floor.clause, candidate=status.arm_label, check_names=names.check_names(status.aspect))
    return f"{forms.said(said)} on {names(status.aspect)}"


def call_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    call: CampaignCall | None,
    *,
    names: AspectNames,
    reports: Mapping[str, Report],
    forms: PageForms,
) -> list[ReportBlock]:
    """The person's call, who made it and when, their reason quoted, and every floor and bar it overrides; nothing
    while none is recorded.

    Every override the call stored is said, as stored, whatever the readings on this page now say of it: one that no
    longer warns is marked so, never dropped. Beside them, a floor broken or a bar missed here that the call does not
    override, and in a choice each pair where another arm is shown better than the decided one. The decided arm is read
    by every key it resolves to (:func:`~threetears.evals.kernel.declaration.resolve_control_arm`), as recording read
    it, so a control stored under an older identity predicate is still found.

    :param campaign: The campaign.
    :param readings: What code read off it.
    :param call: The person's call; None while none is recorded.
    :param names: What the page calls each aspect.
    :param reports: Each aspect's own page, by its label, whose evidence names a bar's measure.
    :param forms: The page's forms, which state each floor's margin.
    :return: The call's lines; none while no call is recorded.
    """
    if call is None:
        return []
    named = next((arm for arm in campaign.arms if arm.variant_key == call.variant_key), None)
    keys = {call.variant_key, *(resolve_control_arm(named).variant_keys if named is not None else [])}
    verb = "keep" if readings.control in keys else "adopt"
    # The decided arm as the page names it (its readings print it by the name every surface prints), never the label
    # the call stored, which a computed lever name reads in another case.
    labels = readings.arm_labels()
    decided = next((labels[key] for key in (call.variant_key, *keys) if key in labels), call.arm)
    head = f"Called: {verb} {decided}, by {call.called_by} on {_date(call.called_at)}"
    if call.run_ids and (added := [run for run in campaign.run_ids if run not in set(call.run_ids)]):
        over = len(call.run_ids)
        head += f", over {over} run{'' if over == 1 else 's'}; {len(added)} added since"
    lines = [f"{head}."]
    if call.reason.strip():
        lines.append(f'Reason: "{" ".join(call.reason.split())}"')
    floors = [status for status in readings.floors if status.arm in keys]
    for key in call.floors_overridden:
        broken = next((status for status in floors if status.floor == key and status.status == "broken"), None)
        if broken is not None:
            lines.append(
                f"The call overrides a broken floor: {_floor_words(floor_of(campaign.floors, key), broken, names, forms)}."
            )
        else:
            lines.append(f"The call overrides the floor {code(key)} (no longer broken).")
    unanswered: dict[str, FloorStatus] = {}
    for status in floors:
        if status.status == "broken" and status.floor not in call.floors_overridden:
            unanswered.setdefault(status.floor, status)
    for key, status in unanswered.items():
        said = _floor_words(floor_of(campaign.floors, key), status, names, forms)
        lines.append(f"The call does not name the broken floor as overridden: {said}.")
    missed = {(bar.aspect, bar.measure): bar for bar in readings.missed_bars() if bar.arm in keys}
    overridden = {(bar.aspect, bar.measure) for bar in call.bars_overridden}

    def measure(aspect: str, key: str) -> str:
        # The bar's measure as the aspect's page names it: a goal check by its declared name, else as the readings do.
        report = reports.get(aspect)
        return measure_name_of(report.bundle, key) if report is not None else code(key)

    def stored(aspect: str, key: str) -> str:
        # A bar the readings no longer hold missed, by the key the call stored, unless it is a goal check's, which is
        # named as the aspect's page names it.
        return measure(aspect, key) if goal_check_of(key) is not None else code(key)

    for bar in call.bars_overridden:
        if (still := missed.get((bar.aspect, bar.measure))) is not None:
            said = still.reason(measure(bar.aspect, bar.measure))
            lines.append(f"The call overrides a missed bar on {names(bar.aspect)}: {said}.")
        else:
            on = names(bar.aspect)
            lines.append(f"The call overrides the bar on {stored(bar.aspect, bar.measure)} on {on} (no longer missed).")
    for (aspect, key), unnamed in missed.items():
        if (aspect, key) not in overridden:
            said = unnamed.reason(measure(aspect, key))
            lines.append(f"The call does not name the missed bar on {names(aspect)} as overridden: {said}.")
    for pair in readings.pairs:
        if pair.ahead is not None and pair.ahead not in keys and keys & {pair.first, pair.second}:
            lines.append(f"{pair.ahead_label or pair.ahead} is shown better than {decided} on {names(pair.aspect)}.")
    return [DisclosureBlock(section="header", source="call", text=line) for line in lines]


#: What a disposition is called in the decisions table; an arm the call adopted is ``Adopted`` (``Kept`` for the
#: control), and an arm nothing was decided about is :data:`_UNDECIDED`.
_DISPOSITION_WORDS: dict[str, str] = {"advanced": "Advanced", "not_advanced": "Not advanced", "stopped": "Stopped"}
_UNDECIDED = "No decision"

#: The flag on a decision whose evidence moved after it was made.
_MOVED = "evidence moved since"


def decision_blocks(
    campaign: EvalCampaign,
    readings: CampaignReadings,
    call: CampaignCall | None,
    dispositions: Mapping[str, DispositionRead],
) -> list[ReportBlock]:
    """What was decided about each arm, one row per arm, every arm in it; nothing while no arm has a disposition.

    A row says the decision (advanced, not advanced, stopped; the call's arm adopted, or kept where it is the control,
    whichever of the two was recorded later), who made it, when, why, and what has moved since: the runs joined, and
    whether the evidence's fingerprint differs from the one it was read against, a decision whose evidence moved
    flagged. An arm decided about stays in every other table: a decision removes nothing. A disposition on an arm
    the readings no longer name keeps its row, by the label it was recorded under.

    :param campaign: The campaign, whose runs date what joined since the call.
    :param readings: What code read off it, which names and orders its arms.
    :param call: The person's call; None while none is recorded.
    :param dispositions: Each arm's disposition read against the evidence the page reads, by variant key.
    :return: The table; none while no disposition is recorded.
    """
    if not dispositions:
        return []
    labels = readings.arm_labels()
    reference = campaign.reference.variant_key if campaign.reference is not None else None
    arms = sorted(labels, key=lambda key: (key != readings.control, key != reference))
    stored = {held.variant_key: held for held in campaign.dispositions}
    arms += [key for key in dispositions if key not in labels]
    called: str | None = None
    if call is not None:
        # The call's arm by every key it resolves to, as recording read it: a control stored under an older identity
        # predicate is the arm the readings name it by.
        named = next((arm for arm in campaign.arms if arm.variant_key == call.variant_key), None)
        keys = [call.variant_key, *(resolve_control_arm(named).variant_keys if named is not None else [])]
        called = next((key for key in keys if key in labels), call.variant_key)
    rows: list[dict[str, TableCell]] = []
    for key in arms:
        label = labels.get(key) or (stored[key].arm if key in stored else key)
        read = dispositions.get(key)
        if call is not None and key == called and (read is None or _later(call.called_at, read.decided_at)):
            joined = len([run for run in campaign.run_ids if run not in set(call.run_ids)]) if call.run_ids else 0
            rows.append(
                table_row(
                    {
                        "arm": label,
                        "decision": "Kept" if key == readings.control else "Adopted",
                        "by": call.called_by,
                        "when": _date(call.called_at),
                        "reason": " ".join(call.reason.split()) or None,
                        # The call's own lines say what moved since it; here only the runs joined.
                        "since": _since(joined, changed=False) if joined else None,
                    }
                )
            )
        elif read is not None:
            moved = read.runs_joined_since > 0 or read.identity_changed
            rows.append(
                table_row(
                    {
                        "arm": label,
                        "decision": _DISPOSITION_WORDS[read.disposition],
                        "by": _decider(read),
                        "when": _date(read.decided_at),
                        "reason": " ".join(read.reason.split()),
                        "since": TableCell(
                            value=_since(read.runs_joined_since, changed=read.identity_changed),
                            flag=_MOVED if moved else None,
                        ),
                    }
                )
            )
        else:
            row = {"arm": label, "decision": _UNDECIDED, "by": None, "when": None, "reason": None, "since": None}
            rows.append(table_row(row))
    columns = [
        TableColumn(key="arm", header="Arm"),
        TableColumn(key="decision", header="Decision"),
        TableColumn(key="by", header="By"),
        TableColumn(key="when", header="When"),
        TableColumn(key="reason", header="Reason"),
        TableColumn(key="since", header="Since"),
    ]
    return [
        TableBlock(
            section="scorecard",
            name="decisions",
            title="What was decided, arm by arm",
            columns=columns,
            rows=rows,
            order="the control or reference first, then each arm as the readings list it",
            total_rows=len(rows),
        )
    ]


def _later(first: str, second: str) -> bool:
    """Whether the instant ``first`` is at or after ``second``; stamps that do not parse compare as text."""
    try:
        return aware_instant(first, "the call") >= aware_instant(second, "the disposition")
    except ValueError:
        # NOSILENT: a stamp that does not parse is ordered as stored text, which ISO-8601 stamps order alike
        return first >= second


def _decider(read: DispositionRead) -> str:
    """Who decided, as the table says it: a model by its id and whom it acted for, else who recorded it."""
    if read.made_by == "model" and read.model is not None:
        return f"{read.model}, for {read.on_behalf_of}" if read.on_behalf_of else read.model
    return read.decided_by


def _since(joined: int, *, changed: bool) -> str:
    """What moved after a decision: the runs joined, and whether the evidence changed; ``nothing`` where neither."""
    said = [f"{joined} run{'' if joined == 1 else 's'} joined"] if joined else []
    if changed:
        said.append("the evidence changed")
    return "; ".join(said) or "nothing"


def _date(stamp: str) -> str:
    """An ISO-8601 instant as the page dates it (``14 Oct 2026``), or as given when it does not parse."""
    try:
        moment = aware_instant(stamp, "the call")
    except ValueError:
        # NOSILENT: an unparseable stamp is printed as stored rather than dropped or reformatted
        return stamp
    return f"{moment.day} {moment:%b %Y}"
