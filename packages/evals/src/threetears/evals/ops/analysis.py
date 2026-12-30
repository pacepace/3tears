"""The analysis side's operations: campaigns, a generation started as a job, and the report read three ways.

A generation is the analysis side's long work, and it follows the same job contract a launch does
(:mod:`threetears.evals.ops.jobs`): :func:`analysis_generate` checks only what its caller can fix cheaply (the
campaign, the named writer, the report budget, the slot), records a running attempt and starts a background task,
returning its job at once. The task prepares — builds the host's ``analyst`` client, holds it to the allowed writers,
checks it is a turn model whose turns can be priced — and only then writes the report (the report writer, on the
host's model and budget); a refusal it meets while preparing ends the attempt ``failed`` with nothing frozen or spent,
and ``job_poll`` reads it. The job's record is the :class:`~threetears.evals.kernel.campaign.EvalAnalysisAttempt` the
generation writes however it ends.

One generation per campaign runs at a time: a second is refused while the first is live, BEFORE it
prepares, because preparing builds a client — work a refused request need not pay for.
"""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any, Final, Literal, NamedTuple, Protocol, cast

from pydantic import Field, ValidationError

from threetears.evals.analysis.bundle.insights import InsightStanding, insight_standing
from threetears.evals.analysis.bar_proposals import BaselineBarProposals, propose_bars
from threetears.evals.analysis.campaigns import (
    add_runs_to_campaign,
    create_campaign,
    refuse_a_campaign_of_no_aspect,
    refuse_an_update_said_wrong,
    remove_runs_from_campaign,
    update_campaign,
)
from threetears.evals.kernel.phase_log import charged, phase_logged
from threetears.evals.kernel.list_pages import (
    LIST_PAGE_SIZE,
    NEXT_DESCRIPTION,
    check_page_limit,
    decode_list_cursor,
    encode_list_cursor,
)
from threetears.evals.analysis.report import ReportBasis, TrialDetail
from threetears.evals.analysis.report.build import AnalysisLead, analysis_campaign_bundle, analysis_lead
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.words import input_arm_tags, reader_arms
from threetears.evals.analysis.report.doc_page.store import stored_headline
from threetears.evals.analysis.report.serialize import ReportFormat, serialize_report
from threetears.evals.analysis.analyst.skill import load_skill
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.campaign_readings import CampaignReadings
from threetears.evals.analysis.doc_analysis import DocAnalysis, doc_analysis
from threetears.evals.analysis.evidence_moved import ReportRuns, moved_since, runs_read
from threetears.evals.analysis.generation_tally import GenerationTally
from threetears.evals.analysis.service import (
    AnalysisGenerationEstimate,
    WrittenAttempt,
    campaign_report,
    describe_insight_id_filters,
    get_analysis,
    record_campaign_call,
    record_arm_disposition,
    record_written_generation,
    refuse_a_misnamed_maker,
    report_doc_report,
    running_analysis_attempt,
)
from threetears.evals.analysis.campaign_title import (
    TITLE_ARMS,
    TITLE_ASPECTS,
    campaign_title,
    declared_title,
    named_title,
    title_arm_name,
)
from threetears.evals.analysis.style import UNDECIDED_TERM, arm_name
from threetears.evals.analysis.report.campaign.answer_blocks import NO_LONGER_READS, retired_generation
from threetears.evals.kernel.report_doc import EvalReportDoc, ReportDoc
from threetears.evals.schema.versioning import REGENERABLE_SCHEMA_VERSION, REPORT_DOC_SCHEMA_VERSION
from threetears.evals.schema.base import EvalBaseModel, VerbatimText
from threetears.evals.kernel.declaration import (
    ArmRole,
    CampaignArm,
    ArmDisposition,
    CampaignCall,
    Disposition,
    Margin,
    OverriddenBar,
    lever_names_of,
)
from threetears.evals.kernel.judge_cases import JUDGE_KIND
from threetears.evals.kernel.campaign import (
    AttemptOutcome,
    ConfidenceTier,
    EvalAnalysis,
    EvalAnalysisAttempt,
    EvalCampaign,
    EvalInsight,
)
from threetears.evals.kernel.errors import (
    ConflictError,
    EvalServiceError,
    JobFenced,
    NotFoundError,
    ProviderRefusedError,
    RefusedInput,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.campaign import EvalGenerationSlot, generation_slot_id
from threetears.evals.kernel.job_leases import (
    ANALYSIS_JOB,
    LEASE_WRITE_ATTEMPTS,
    note_job_fault,
    settle_job_record,
    write_held_record,
)
from threetears.evals.kernel.inner_ceilings import writer_turns
from threetears.evals.kernel.job_timeout import EvalJobTimeout, timed_out_detail
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.storage import CampaignsPage, UnreadableRecordError
from threetears.evals.kernel.provider import describe_failure, traceback_is_safe
from threetears.evals.kernel.refusals import job_refusal
from threetears.evals.kernel.host import EvalHost, HostProfile, PersonOperation
from threetears.evals.ops.analyst import snapshot_input
from threetears.evals.ops.analysis_listed import (
    NOTHING_LISTED,
    AnalysisHead,
    ListedAnalysis,
    ListedArm,
    ListedEvidence,
    ListedReportDoc,
    kept_listed,
    regenerate_words,
)
from threetears.evals.ops.host import AnalysisGeneration, OpsHost
from threetears.evals.ops.jobs import JobHandle, JobsStarted, analysis_job_id, generation_key
from threetears.evals.ops.report_writer.loop import TurnModel, WriterLimits
from threetears.evals.ops.report_writer.tally import ReportBudget, Tally
from threetears.evals.ops.report_writer.write import ReportNotStored, ReportWritten
from threetears.evals.ops.runs import attested_person
from threetears.evals.ops.schedule_bars import schedule_window_proposals
from threetears.evals.schema.reading_states import Maker
from threetears.evals.run.curation import delete_analysis, delete_insight, set_analysis_archived, set_campaign_archived
from threetears.evals.schema.completion import BoundCompletionClient
from threetears.evals.schema.out_of_run_spend import OutOfRunSpend
from threetears.evals.schema.models import DECLARED_NAME_CHARS, EvalRun, utc_now_iso
from threetears.evals.schema.logs import contain, contained, get_logger
from threetears.evals.kernel.remedies import FIND_ANALYSIS, FIND_CAMPAIGN, FIND_INSIGHT, FIND_RUN, WRITER_REMEDY


log = get_logger(__name__)

#: The catalogue action that records a campaign call: its ``Action`` name, and the ``operation`` the host's
#: ``attests_person`` check is asked about.
CAMPAIGN_RECORD_ACTION: Final[PersonOperation] = "campaign_record"

#: The catalogue action that records a disposition on one arm: its ``Action`` name, and the ``operation`` the host's
#: ``attests_person`` check is asked about.
CAMPAIGN_DISPOSITION_ACTION: Final[PersonOperation] = "campaign_disposition"


#: The most characters a campaign's name may hold when it is created or renamed: a qualifier beside the title code
#: builds (:func:`campaign_title`), as short as any declared short name. A name stored longer before the cap still
#: reads and lists; only a write is held to it.
CAMPAIGN_NAME_CHARS = DECLARED_NAME_CHARS

#: What a name over the cap is told to do instead.
CAMPAIGN_NAME_REMEDY = (
    f"name the campaign in at most {CAMPAIGN_NAME_CHARS} characters, and put the detail (the arms, the round, the case "
    "count, sweep or declared) in question or description"
)

#: The most characters a listing's short question holds, its ellipsis included.
QUESTION_SHORT_CHARS = 100

#: The longest an outcome with its warnings is spelled out; past it the warnings are counted (`2 warnings`).
OUTCOME_SHORT_CHARS = 48

#: Where a campaign's report stands, as a listing shows it: ``none``, no live analysis; ``written``, one this build reads
#: over the runs the campaign holds now; ``needs_regeneration``, one it cannot read, a report plan (rendered code-only),
#: or one written over other runs than the campaign holds now.
ReportState = Literal["none", "written", "needs_regeneration"]


class CampaignLineArm(EvalBaseModel):
    """One declared arm of a campaign, as a listing shows it."""

    label: str
    short_name: str | None = Field(description="The name the arm declares for where space is tight; None when none.")
    role: ArmRole


class CampaignLineCall(EvalBaseModel):
    """The call recorded over a campaign's readings, as a listing shows it."""

    arm: str = Field(description="The label of the arm the call names.")
    reason: str = Field(description="Why, in the words it was recorded with.")
    made_by: Maker | None = Field(
        default=None,
        description="A person or a model; None where the call recorded neither, which is never read as a person's.",
    )
    model: str | None = Field(default=None, description="The model that made a model's call, by id.")
    on_behalf_of: str | None = Field(default=None, description="Who a model made its call for, where it said.")


class CampaignLineReport(EvalBaseModel):
    """A campaign's reported analysis (its newest live one), as a listing shows it."""

    analysis_id: str
    headline: str = Field(
        description=(
            "What the report says, in one line. A report document is listed by its own headline, every figure key "
            "written out as its page prints it, a draft's marked `Draft: ` (DRAFT_HEADLINE); a retired writer's "
            "analysis, a document that no longer reads or a report with no document is listed by code's verdict over "
            "the evidence it was written from, never a writer's words (the verdict AnalysisLine.verdict ends with); one "
            "this build cannot read by its regenerate line. Never a warning: those are caveats."
        )
    )
    caveats: list[str] = Field(
        default_factory=list,
        description=(
            "What qualifies the headline, written by code over the evidence the report was written from, in its "
            "page's own words: each arm missing a bar, then each candidate breaking a floor, then the one line on "
            "when its criteria were set, where one holds (the lines AnalysisLine.verdict opens with), and last, over "
            "evidence of an earlier shape this build reads as stored, the one line saying so (the line "
            "AnalysisLine.verdict closes with). Empty with none, and for a report this build cannot read."
        ),
    )
    why_regenerate: str | None = Field(
        description=(
            "Why the report needs regeneration (report_state needs_regeneration): this build cannot read it, it is a "
            "report plan, its document's snapshot no longer reads, or the campaign holds other runs than it was "
            "written over. None when it is written."
        )
    )
    generated_at: str
    generator_model: str
    cost_usd: float | None = Field(
        description=(
            "What generating it cost in US dollars, summed over its attempt's calls; None when any call was unpriced "
            "(unpriced_calls), never 0, or when no attempt records it."
        )
    )
    unpriced_calls: int = Field(ge=0, description="Its attempt's calls whose cost was never observed; 0 with none.")
    draft: bool = Field(
        default=False,
        description=(
            "Whether the report is a draft: its editor's review left a blocking finding open, so its page says so "
            "first (AnalysisLine.draft). False for a finished report, a memo or a plan."
        ),
    )


class CampaignLine(EvalBaseModel):
    """One campaign, as a listing shows it."""

    id: str
    title: str = Field(
        default="",
        description=(
            "What the campaign compares, built by code on every read and never stored: `<arms> · <measure> (<name>)`. "
            "The arms are its declared arms' short names (else labels), control first, joined ` vs `, or, past "
            f"{TITLE_ARMS}, `<control> vs N candidates`; a campaign declaring none names the distinct candidate models "
            "of its runs, and a judge campaign counts its judges. The measure is its aspects' printed names, or past "
            f"{TITLE_ASPECTS} `N aspects`; an aspect the engine labelled (`classify`, `score`) by the campaign's name. "
            "Each name once: the arms are left out where the name names every one (`<name> · <measure>`), the measure "
            "where it is the name or an arm, and the name alone stands where nothing else is left. Nothing from a "
            "call, a recommendation or a verdict enters it. A report page heads with the name alone."
        ),
    )
    name: str
    subject_id: str
    behavior: str
    run_count: int
    archived: bool
    exploratory: bool = Field(
        description="Whether no aspect of the campaign declares a design — derived on every read, never stored"
    )
    aspects: list[str] = Field(description="The labels of the campaign's aspects, in order; at least one.")
    created_at: str = Field(default="", description="When the campaign was created (ISO-8601).")
    question: str = Field(default="", description="The question it asks of its arms, as declared; empty asks none.")
    question_short: str = Field(
        default="",
        description=(
            f"The question whole, its spaces collapsed, where it is at most {QUESTION_SHORT_CHARS} characters; empty "
            "where it is longer (read question) or it asks none. Never cut: a listing prints a question whole or not "
            "at all."
        ),
    )
    arms: list[CampaignLineArm] = Field(
        default_factory=list,
        description=(
            "Its declared arms, control first, one declared before its runs included. A campaign that declares no candidate reads each other variant among "
            "its runs as one, which only its report lists."
        ),
    )
    call: CampaignLineCall | None = Field(default=None, description="The call recorded over it; None until one is.")
    verdict_short: str | None = Field(
        default=None,
        description=(
            "Where it stands in a few words, written by code and never by a model: from the recorded call, `Keep "
            "<arm>` for the control and `Adopt <arm>` for a candidate; else from the one arm its report document "
            "recommends (`EvalAnalysis.recommended_variant_key`), the same way, a draft's marked `Draft: ` as its "
            "headline is (`Draft: Keep <arm>`); `No call` for a report recommending no arm or more than one, and for "
            "one written over a run that did not finish; None "
            "with neither a call nor a report. report.headline is the long form."
        ),
    )
    outcome_short: str | None = Field(
        default=None,
        description=(
            "What the evidence says in a few words, read by code off its report's frozen readings and never from the "
            "writer's prose or by cutting the headline; distinct from verdict_short, which is the decision. Arms are "
            "named by their short names (else labels). The answer leads and a warning only qualifies it. A change: "
            "`<arm> improved` or `<N> candidates improved` where a candidate is shown better, else "
            "`Undecided` where some candidate's reading is undecided and none is shown worse, else `No candidate "
            "improved` (a candidate shown worse, or every one shown within its margin). A choice: `<arm> ahead` "
            "where one arm is shown ahead of another and behind none, else `Arms differ` where any pair separates, else "
            "`Undecided` where the evidence separates no pair. A measurement: `Measured`. `No readings yet` where the readings hold no row of their kind. "
            "`Did not finish` where a run the report was written over did not finish and still has not, whatever "
            "its readings: its headline says what stopped it. None once that run has finished or left the campaign: "
            "the report needs regeneration. "
            "Where the arms the answer names (the improving arms, the leader, the measured arm) broke a floor or "
            "missed a bar it adds `, broke a floor`, `, missed a bar` or `, broke a floor and missed a bar` (floor "
            "first; `Measured, <arm> missed a bar` names the arm; several arms count, `2 candidates improved, 1 broke "
            "a floor`), and past "
            f"{OUTCOME_SHORT_CHARS} characters counts the warnings (`, 2 warnings`). A warning on an arm the answer "
            "does not name changes nothing. None with no reported analysis, or one this build cannot read."
        ),
    )
    report_state: ReportState = Field(default="none", description="Where its report stands (`report`).")
    report: CampaignLineReport | None = Field(
        default=None, description="Its reported analysis; None exactly when report_state is `none`."
    )
    aspect_runs: dict[str, list[str]] = Field(
        default_factory=dict,
        description=(
            "The campaign's runs by aspect: each aspect's label (every one of `aspects`) to the ids of the runs it "
            "holds, in the campaign's order. Their union is what `feeds` reads an exploratory campaign's runs from, "
            "and its size is `run_count`."
        ),
    )
    feeds: list[str] = Field(
        default_factory=list,
        description=(
            "For an exploratory campaign, the ids of the declared campaigns of its scope holding any of its runs (the "
            "ones that adopted its aspects), oldest first; empty for a declared campaign or one no other holds."
        ),
    )


class CampaignListing(EvalBaseModel):
    """One page of a scope's campaigns, newest first by created_at and id."""

    campaigns: list[CampaignLine]
    next: str | None = Field(description=NEXT_DESCRIPTION)


#: How long a start waits for an in-process generation whose attempt has already ended to finish unwinding (releasing
#: its client and its slot) before refusing it as still running. Unwinding is a few store writes, so this is generous.
ENDED_TASK_UNWIND_S = 30.0

#: What a campaign's question is, said once for the operations and the actions that take it.
QUESTION_DESCRIPTION = (
    "The one question the campaign asks of its arms, in the operator's words: what would make a candidate the one to "
    "adopt. A decision rule is never written here; its clauses are floors. Empty asks none."
)

#: What a campaign's arms are, said once.
ARMS_DESCRIPTION = (
    "The arms, each {label, role: control|candidate (default candidate), reference?, short_name?, and coordinates or "
    "from_run_ids}: a contestant stack. coordinates declares it before any run, one declared level of every axis the "
    "aspects' designs declare ({model: model-a, temperature: 0.2}); its first run to join fixes its stack, and "
    "replicate: 2 beside them declares an arm's A/A arm. from_run_ids reads it from runs one of the campaign's aspects "
    "holds, all carrying one variant key. Declare the control ahead: one named after its results are in is reported "
    "as set late. short_name is what a page prints for the arm where space is tight (chart "
    f"labels, table cells), at most {DECLARED_NAME_CHARS} characters and no other arm's label or short name; omitted, "
    "the page computes one from what differs from the control. One control at most, read first, on a declared "
    "campaign only. An exploratory campaign names no control; reference: true marks one candidate as its reference "
    "instead, listed first and drawn against by a blind pair read, with nothing tested against it. Omitted, an "
    "adopted campaign's arms are carried and every other variant among the runs is read as a candidate."
)

#: What a campaign's aspects are, said once.
ASPECTS_DESCRIPTION = (
    "Where the question is measured, each {label?, short_name?, template_id?, margin?, design?, run_ids?}. label "
    "omitted names the aspect after the campaign's behavior, each / written - (tools/search is tools-search, as "
    "aspect_label_for writes it); one aspect at most omits it. short_name is what a page prints for the aspect in "
    f"table cells and sentences, at most {DECLARED_NAME_CHARS} characters and no other aspect's label or short name; "
    "omitted, the label is printed whole. design is what the aspect sets out to learn: axes (at least one: {axis_id, reader_name?, values: [{content, display}], rationale?}, each axis_id a "
    "lever or open-family member this host declares; reader_name, what every page calls the lever, omitted takes the "
    "name the host declares for it), held_fixed ({stimulus: controlled|uncontrolled, stimulus_reason "
    "(required when uncontrolled), apparatus: commissioned|witnessed}), and optionally merit_axes, bars "
    "([{measure_id, threshold, direction}], no looser than the registered ones), guardrail_margins, merit_priority, "
    "intended_repetitions, primary_readings ([reading, ...]: the readings the question is decided on, declared "
    "before the results, each a measure key, a goal-state check's verbatim text, a judged dimension or passed for the "
    "pass rate, on an asked merit axis; the decision family is then those alone and every other reading is a lead, "
    "called nothing; declared after the first result, they are named as set late and every reading they could have been "
    "picked from decides; omitted, the pass rate decides, with cost, latency and reliability where merit_axes names "
    "them), planned_looks (how many times you will read the results, declared before the first: each look planned may "
    "spend an even share of the 5% chance of a false call, a read after more runs join is one more look, and a look past "
    "the plan calls nothing; omitted, the first look may spend half, the second a sixth, the third a twelfth), and "
    "pass_checks ([check, ...]: what a pass is made of here, each a goal-state check's verbatim text, a judged "
    "dimension or a check measure's key; a trial passes when each of these it was graded on holds, every other check "
    "is reported on its own and fails no trial, and omitted, a pass holds every check). margin, in points of a 0-100 pass rate, is the drop below the control you accept "
    "there: a version shown within it is no worse than the margin. It is optional and never assumed: it makes a question of a control a non-inferiority "
    "one, a question without it is a superiority question read against zero, and a campaign naming no control never "
    "states one (it holds its arms to bars). template_id "
    "omitted is the one template every "
    "run of the aspect ran. Labels are unique, and a run belongs to one aspect."
)

#: What a campaign's floors are, said once.
FLOORS_DESCRIPTION = (
    "Lines a candidate is warned for crossing, each {aspect, clause}: clause {kind: rate_drop, max_points, reading?} "
    "(no pass rate, or the named one, may drop by more than max_points) or {kind: cost_lower} (it must cost less per "
    "reply). A floor warns and never blocks or removes an option; read broken on an asked aspect, it caps the "
    "candidate's standing in code's dominance read. It is read on an aspect that declares a design, of a campaign "
    "that names a control: without one a floor is read against nothing, and a bar is declared instead. Each aspect, "
    "kind and reading once."
)

#: What a margin given at adoption is, said once.
MARGINS_DESCRIPTION = (
    "An adopted aspect's label to its margin, in points of a 0-100 pass rate, more than 0 and less than 100: a margin "
    "declared at adoption, carrying the time it was added."
)

#: What primary readings given at adoption are, said once.
PRIMARY_READINGS_DESCRIPTION = (
    "An adopted aspect's label to its primary readings ([reading, ...], as an aspect's design names them): set on the "
    "aspect's design at adoption, carrying the time they were set, so the question is decided on those readings alone "
    "and every other reading is a lead, called nothing. Set after the aspect's first stored result, each is named as "
    "set late, and the question is decided on every reading they could have been picked from; the adopted aspect keeps "
    "its own times. A reading the aspect's asked axes cannot decide on is refused, listing the ones offered."
)

#: What pass checks given at adoption are, said once.
PASS_CHECKS_DESCRIPTION = (
    "An adopted aspect's label to the checks its pass is made of ([check, ...], as an aspect's design names them): set "
    "on the aspect's design at adoption, so its stored results are read under them with nothing run again. Set after "
    "the aspect's first stored result, they are named as set late; the adopted aspect keeps its own times. A name that "
    "is no check a trial there passes or fails is refused, listing the ones offered."
)

#: What adopting another campaign's aspects means, said once.
ASPECTS_FROM_DESCRIPTION = (
    "Campaigns of this scope whose aspects this one adopts whole — template, runs, design, margin, and when its design "
    "was declared and its question asked — with their floors and arms: each a campaign id, or {campaign_id, label} to "
    "adopt a campaign's one aspect under another label. An adopted aspect keeps its readings' standing; what this "
    "campaign adds to it (a question, a floor, a margin, an arm) carries the time it was added. An adopted aspect keeps "
    "its short_name, and an adopted arm its own. Two aspects under one label or printed alike, or one run in two of "
    "them, are refused."
)

#: What naming a campaign's aspects is, said once.
SHORT_NAMES_DESCRIPTION = (
    "An aspect's label to its short name, what a page prints for it in table cells and sentences (at most "
    f"{DECLARED_NAME_CHARS} characters, no other aspect's label or short name), or to null to print its label whole. An aspect "
    "not named keeps its own. Editable once runs have joined, since it changes nothing any run measures; refused "
    "beside aspects, whose own short_name says it."
)

#: What naming a campaign's arms is, said once.
ARM_SHORT_NAMES_DESCRIPTION = (
    "A named arm's label to its short name, what a page prints for it where space is tight (at most "
    f"{DECLARED_NAME_CHARS} characters, no other arm's label or short name), or to null to let the page compute one. "
    "An arm not named keeps its own. Editable once runs have joined, since it changes nothing any run measures."
)

#: What saying a campaign is exploratory means, said once for the operations and the actions that take it.
EXPLORATORY_DESCRIPTION = (
    "True says no aspect of the campaign declares a design: someone learning to run evals, or testing an intuition "
    "with no settled question. Its report and analysis say once that its readings confirm nothing, and each aspect's "
    "design is inferred from its runs; it names no question, floor, margin or control, and may name its arms and "
    "mark one as its reference (arms, reference: true), which adds no test or verdict. Required when no aspect declares a "
    "design, and refused beside one. An assertion checked and never stored: a campaign is exploratory exactly while "
    "no aspect declares a design."
)

#: What a campaign's monthly volume is, said once for the operations and the actions that take it.
VOLUME_DESCRIPTION = (
    "How many replies the subject serves a month (or whatever its cost counts), an estimate being enough: with it a "
    "report says what each arm costs a month. It scales prices and judges no reading, so it can be stated or changed "
    "after results exist; a report already written keeps the volume it was written with until it is regenerated."
)

#: What the control run is, said once for the operation and the action.
CONTROL_RUN_DESCRIPTION = (
    "One of the campaign's runs whose variant becomes the control arm, the stack every other is read against: its "
    "variant key is resolved from the run, so nobody types it. Needs a declared campaign; an exploratory one marks a "
    "reference in arms instead. Null clears the control; omitted leaves it as it is."
)

#: What an aspect named beside a membership change is, said once.
MEMBERSHIP_ASPECT_DESCRIPTION = (
    "The label of the aspect the runs join or leave. Omitted, each run joins the one aspect gathered on the template "
    "it ran (a campaign of one aspect takes every run), and leaves the aspect holding it."
)


class CampaignDefinition(EvalBaseModel):
    """What creating a campaign names: what it is called, its subject and behavior, its question, arms, aspects and
    floors, and the campaigns whose aspects it adopts.

    It declares a design on some aspect or says ``exploratory``, exactly one: a campaign none of whose aspects declares
    one is exploratory, which its report and analysis say once at the top, so the caller chooses that rather than
    falling into it.
    """

    name: str = Field(
        description=(
            f"The campaign's name: at most {CAMPAIGN_NAME_CHARS} characters, the qualifier beside the title code builds; "
            "the detail goes in question or description."
        ),
        # Stated in the schema for a host's form; campaign_create enforces it, with the remedy (CAMPAIGN_NAME_REMEDY).
        json_schema_extra={"maxLength": CAMPAIGN_NAME_CHARS},
    )
    subject_id: str
    behavior: str
    description: str = ""
    question: str = Field(default="", description=QUESTION_DESCRIPTION)
    arms: list[dict[str, Any]] = Field(default_factory=list, description=ARMS_DESCRIPTION)
    aspects: list[dict[str, Any]] = Field(default_factory=list, description=ASPECTS_DESCRIPTION)
    floors: list[dict[str, Any]] = Field(default_factory=list, description=FLOORS_DESCRIPTION)
    margins: dict[str, Margin] = Field(default_factory=dict, description=MARGINS_DESCRIPTION)
    primary_readings: dict[str, list[str]] = Field(default_factory=dict, description=PRIMARY_READINGS_DESCRIPTION)
    pass_checks: dict[str, list[str]] = Field(default_factory=dict, description=PASS_CHECKS_DESCRIPTION)
    aspects_from: list[str | dict[str, str]] = Field(default_factory=list, description=ASPECTS_FROM_DESCRIPTION)
    volume_per_month: float | None = Field(default=None, ge=0, description=VOLUME_DESCRIPTION)
    exploratory: bool = Field(default=False, description=EXPLORATORY_DESCRIPTION)


class CampaignChanges(EvalBaseModel):
    """What an update of a campaign may change: its name, its description, its declaration and its control, and its
    arms (``arms``, replacing them whole: an exploratory campaign's at any time, a declared one's while it holds no
    run) — each only when given.

    Membership is not here: runs join and leave through :func:`campaign_runs_add` and :func:`campaign_runs_remove`,
    whose rules a generic update would skip. An omitted field is left as stored; ``aspects`` replaces the aspects
    whole, and ``control_from_run_id`` given as null clears the control — told apart from omitted by the fields the
    caller set.
    """

    name: str | None = Field(
        default=None,
        min_length=1,
        description=f"The campaign's new name, at most {CAMPAIGN_NAME_CHARS} characters.",
        # Stated in the schema for a host's form; campaign_update enforces it, with the remedy.
        json_schema_extra={"maxLength": CAMPAIGN_NAME_CHARS},
    )
    description: str | None = Field(default=None, description="The campaign's new description.")
    question: str | None = Field(default=None, description=QUESTION_DESCRIPTION)
    aspects: list[dict[str, Any]] | None = Field(default=None, description=ASPECTS_DESCRIPTION)
    floors: list[dict[str, Any]] | None = Field(default=None, description=FLOORS_DESCRIPTION)
    short_names: dict[str, str | None] | None = Field(default=None, description=SHORT_NAMES_DESCRIPTION)
    arm_short_names: dict[str, str | None] | None = Field(default=None, description=ARM_SHORT_NAMES_DESCRIPTION)
    # One description with the create's, since the action names both `campaign_arms`: on an update they replace those
    # the campaign names whole, at any time on an exploratory one, and on a declared one only while it holds no run.
    arms: list[dict[str, Any]] | None = Field(default=None, description=ARMS_DESCRIPTION)
    volume_per_month: float | None = Field(default=None, ge=0, description=VOLUME_DESCRIPTION)
    exploratory: bool = Field(default=False, description=EXPLORATORY_DESCRIPTION)
    control_from_run_id: str | None = Field(default=None, min_length=1, description=CONTROL_RUN_DESCRIPTION)


#: What wrote a stored analysis: ``memo``, the memo writer (every analysis stored before the report planner), and
#: ``plan``, the report planner, both retired writers; or ``doc``, the report writer (the analyst and the report
#: editor), which writes every analysis ``analysis_generate`` generates now.
AnalysisBasis = Literal["memo", "plan", "doc"]


class AnalysisLine(EvalBaseModel):
    """One stored analysis, as a listing shows it."""

    id: str
    campaign_id: str
    title: str = Field(
        description=(
            "What the analysis compares, in a few words, as the report's first line heads it: `<arms> · <measure> "
            "(<campaign name>)`, built by code from the campaign bundle frozen with the analysis, never stored and "
            "never carrying a call, a recommendation or a verdict."
        )
    )
    basis: AnalysisBasis = Field(
        description=(
            "What wrote the analysis: `memo` (the memo writer) or `plan` (the report planner), retired writers whose "
            "analyses report_read renders code-only and whose findings count none, or `doc` (the report writer; "
            "findings count the document's claims, report_doc_id names it, and report_read carries it)."
        )
    )
    report_plan_id: str | None = Field(
        description="The id of the report plan a `plan` analysis was written as; None for a memo or a document."
    )
    report_doc_id: str | None = Field(
        default=None, description="The id of the report document a `doc` analysis links; None for a memo or a plan."
    )
    verdict: str = Field(
        description=(
            "The report's verdict line over the evidence the analysis was written from, as code writes it — never a "
            "headline a writer wrote. It leads, as the report does, with every bar an arm misses and then every floor "
            "a candidate breaks, each in the report's own words; with neither, it is the verdict alone. Over evidence "
            "of an earlier shape this build reads as stored, the one line saying so follows it (the line the report's "
            "page opens with), and needs_regeneration stays None."
        )
    )
    findings: int = Field(
        ge=0,
        description=("How many claims the report document holds; 0 for a memo or a plan, which is never read."),
    )
    recommendations: int = Field(
        ge=0,
        le=1,
        description=(
            "How many recommendations it makes: one, or none for a measurement, a choice with no clear winner, a "
            "plan's trade-off or no call, or a document recommending no arm or more than one."
        ),
    )
    draft: bool = Field(
        default=False,
        description=(
            "Whether a `doc` analysis's report is a draft: its editor's review did not clear it, so its page says so "
            "first and lists the findings left open (EvalReportDoc.draft). False for a finished report, a memo or a "
            "plan, and for a document that no longer reads, whose line leads with the regenerate line instead."
        ),
    )
    generator_model: str
    generated_at: str
    archived: bool
    needs_regeneration: str | None = Field(
        default=None,
        description=(
            "Why this build cannot read the analysis, and what to do. A report document that no longer reads (its "
            "shape moved, it was deleted apart from it, or its snapshot is gone) is rendered code-only by report_read: "
            "its line is the one "
            "regenerate line, then why in parentheses where there is more to say, and it counts no findings. Every "
            "memo and every report plan is rendered code-only too, its line the retired writer's (which writer wrote "
            "it, and to regenerate). None when it reads."
        ),
    )


class AnalysisListing(EvalBaseModel):
    """One page of a campaign's stored analyses, newest first by created_at and id."""

    campaign_id: str
    analyses: list[AnalysisLine]
    next: str | None = Field(description=NEXT_DESCRIPTION)


class ReportDocument(EvalBaseModel):
    """A campaign's report, serialized in one form."""

    campaign_id: str
    basis: ReportBasis = Field(
        description=(
            "`analysis` when the report renders a written report (the campaign's analysis, or a report document read "
            "by its id); `code_only` when it renders the campaign's evidence alone: it has no analysis, or "
            "needs_regeneration says why the one it has is not rendered."
        )
    )
    analysis_id: str | None = Field(
        description=(
            "The campaign's analysis the report renders, or stands in for where needs_regeneration is set; None when "
            "it has none, and for a report document read by its id."
        )
    )
    analysis_basis: AnalysisBasis | None = Field(
        default=None,
        description=(
            "What wrote that analysis: `memo` (the memo writer) or `plan` (the report planner), retired writers whose "
            "analyses this version renders code-only, or `doc` (the report writer, whose stored document is `doc`); "
            "None with no analysis."
        ),
    )
    doc: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The stored report document the report renders, as `report-doc/1` JSON (its prose names figures by key); "
            "None for any other report."
        ),
    )
    needs_regeneration: str | None = Field(
        default=None,
        description=(
            "Set where the report stands in, code-only, for an analysis or report document this version no longer "
            "reads (a document that no longer validates, or whose snapshot is gone): the one regenerate line, which "
            "the page's first screen prints too, then why in parentheses. For an analysis a retired writer wrote "
            "(every report-plan analysis), the retired writer's line in its place. The JSON body carries it too. None "
            "otherwise."
        ),
    )
    draft: bool = Field(
        default=False,
        description=(
            "Whether the report rendered is a draft: its stored document's editor's review did not clear it, so the "
            "page's first line under its masthead says so and its appendix lists the findings left open. False for a "
            "finished report and for any report that renders no report document."
        ),
    )
    format: ReportFormat
    body: VerbatimText = Field(
        description="The report in that form, exactly as its serializer wrote it: Markdown, canonical JSON, or "
        "HTML (one page whose one script is the kit's, or, static, with no script and no link). A report "
        "document's Markdown and HTML are the page it draws; its JSON is the campaign's, with `report_doc` the "
        "stored document (and, asked for, `report_doc.sessions`, its transcripts)."
    )


class AnalysisDeleted(EvalBaseModel):
    """What deleting an analysis removed: the analysis, never the insights it minted."""

    analysis_id: str
    campaign_id: str


#: Where an insight stands, read from the analysis that minted it at every read and never stamped on the
#: insight (:func:`~threetears.evals.analysis.bundle.insights.insight_standing`): ``live`` — fed to later
#: generations as prior context; ``retracted`` — its analysis is archived, so no generation reads it;
#: ``orphaned`` — its analysis was deleted, so it is still read but its provenance cannot be followed.
InsightStandingName = Literal["live", "retracted", "orphaned"]


class InsightLine(EvalBaseModel):
    """One insight in the ledger, as a listing shows it."""

    id: str
    subject_id: str
    statement: str
    confidence: ConfidenceTier
    scope: str = Field(description="Where the insight applies, as the analysis wrote it (free text).")
    observed_at: str
    source_campaign_id: str
    source_analysis_id: str
    standing: InsightStandingName = Field(
        description="live (fed to later generations as prior context), retracted (its analysis is archived) or "
        "orphaned (its analysis was deleted; still read, provenance lost)."
    )


class InsightListing(EvalBaseModel):
    """One page of the scope's insights, newest observation first, and the filters they were read under."""

    subject_id: str | None = Field(description="The subject filter, when one narrowed the read.")
    source_campaign_id: str | None = Field(description="The campaign filter, when one narrowed the read.")
    filters: str = Field(description="The id filters that narrowed the read, in words; empty when none did.")
    insights: list[InsightLine]
    next: str | None = Field(description=NEXT_DESCRIPTION)


class InsightDetail(EvalBaseModel):
    """One insight in full — as stored — and where it stands."""

    insight: EvalInsight
    standing: InsightStandingName


class InsightDeleted(EvalBaseModel):
    """What deleting an insight removed: the one insight, never the analysis that minted it."""

    insight_id: str
    source_campaign_id: str


def _standing_of(insight: EvalInsight, standing: InsightStanding) -> InsightStandingName:
    if insight.id in standing.retracted:
        return "retracted"
    if insight.id in standing.orphaned:
        return "orphaned"
    return "live"


def _insight_standing(host: EvalHost, insights: list[EvalInsight], scope_id: str) -> InsightStanding:
    archived = host.storage.analyses_archived([insight.source_analysis_id for insight in insights], scope_id)
    return insight_standing(insights, archived.get)


def _campaign_line(campaign: EvalCampaign) -> CampaignLine:
    return CampaignLine(
        id=campaign.id,
        name=campaign.name,
        subject_id=campaign.subject_id,
        behavior=campaign.behavior,
        run_count=len(campaign.run_ids),
        archived=campaign.archived,
        exploratory=campaign.exploratory,
        aspects=[aspect.label for aspect in campaign.aspects],
        aspect_runs={aspect.label: list(aspect.run_ids) for aspect in campaign.aspects},
        created_at=campaign.created_at,
        question=campaign.question,
        question_short=_whole_question(campaign.question),
        arms=[
            CampaignLineArm(label=arm.label, short_name=arm.short_name, role=arm.role) for arm in campaign.named_arms
        ],
        call=(
            CampaignLineCall(
                arm=campaign.call.arm,
                reason=campaign.call.reason,
                made_by=campaign.call.made_by,
                model=campaign.call.model,
                on_behalf_of=campaign.call.on_behalf_of,
            )
            if campaign.call is not None
            else None
        ),
    )


class _Frozen(NamedTuple):
    """A stored analysis's frozen campaign bundle, put back together once for everything a line reads off it: the
    bundle, or why it does not read (and so why its report needs regeneration)."""

    bundle: CampaignBundle | None
    unreadable: str | None


def _frozen(analysis: EvalAnalysis) -> _Frozen:
    """Put an analysis's frozen campaign bundle back together, or say why it does not read: a bundle of another shape
    (refused in the reader's words), or one whose frame and aspects do not belong together (a corrupt record). Either
    is one analysis's fault, recorded on its line, never a refusal of the listing or the write that lists it."""
    try:
        return _Frozen(analysis_campaign_bundle(analysis), None)
    except RefusedInput as unreadable:
        # NOSILENT: a bundle of another shape; the line names it and the regeneration in needs_regeneration.
        return _Frozen(None, regenerate_words(unreadable))
    except ValueError as corrupt:
        # NOSILENT: the frame names other aspect bundles than the analysis holds, or a frozen bundle fails its own
        # model; the line names it and the regeneration in needs_regeneration, where an operator reads it.
        return _Frozen(
            None,
            f"analysis {analysis.id}'s frozen evidence does not read back together ({corrupt}); generate the analysis "
            "again (analysis_generate)",
        )


def _reader_arms(frozen: CampaignBundle) -> list[CampaignArm]:
    """The frozen bundle's arms as a page names them, for print only
    (:func:`~threetears.evals.analysis.report.words.reader_arms`), two read alike told apart by the tag the campaign's
    report document wears them by, as the line's headline and caveats name them."""
    return reader_arms(frozen, input_arm_tags(frozen))


def _named_arm(
    variant_key: str | None, label: str | None, campaign: EvalCampaign, evidence: ListedEvidence | None
) -> str | None:
    """``Keep <arm>`` when an arm is the control, else ``Adopt <arm>``, the arm printed as the title prints it
    (:func:`~threetears.evals.analysis.campaign_title.title_arm_name`); None where no arm matches.

    The arm is found by its variant key, which is what a call or a recommendation decided: among the campaign's
    declared arms, then among the arms its report resolved (its evidence's, each of whose keys names it). Only
    where no key matches is it found by its label."""
    held = [(arm.role, arm.label, frozenset({arm.variant_key}), title_arm_name(arm)) for arm in campaign.arms]
    if evidence is not None:
        held += [(arm.role, arm.label, frozenset(arm.keys), arm.said) for arm in evidence.arms]
    found = next(
        ((role, said) for role, _, keys, said in held if variant_key is not None and variant_key in keys), None
    )
    found = found or next(((role, said) for role, held_as, _, said in held if held_as == label), None)
    if found is None:
        return None
    role, said = found
    return f"{'Keep' if role == 'control' else 'Adopt'} {said}"


def _decided(call: CampaignCall, campaign: EvalCampaign, evidence: ListedEvidence | None, profile: HostProfile) -> str:
    """A recorded call in a few words (:func:`_named_arm`); an arm no longer found reads as a candidate, by its label
    as pages print a computed one (``careful``, never ``candidate=careful``), its levers by their stored reader names:
    the evidence's, else the campaign's declared axes' and the host's (:func:`_lever_names`)."""
    named = _named_arm(call.variant_key, call.arm, campaign, evidence)
    return named or f"Adopt {arm_name(call.arm, declared=_lever_names(campaign, evidence, profile)).label}"


def _lever_names(campaign: EvalCampaign, evidence: ListedEvidence | None, profile: HostProfile) -> dict[str, str]:
    """What every page calls each lever of ``campaign``, by id: as its report's evidence stores them where it has one;
    else as its declared axes store them, and the host declares the levers its arms set
    (:func:`~threetears.evals.kernel.declaration.lever_names_of`)."""
    if evidence is not None:
        return evidence.lever_names
    return lever_names_of(
        {lever for arm in campaign.arms for lever in arm.levers or {}},
        [aspect.design for aspect in campaign.aspects if aspect.design is not None],
        profile,
    )


#: Why a report written over a run that did not finish needs regeneration once that run has finished or left the
#: campaign: what it froze is no longer the campaign's evidence.
FINISHED_SINCE = (
    "the report was written over a run that had not finished, which has since finished or left the campaign; "
    "generate it again (analysis_generate)"
)


#: What a listing line says the evidence shows where a run its report was written over did not finish
#: (:attr:`CampaignLine.outcome_short`): no reading in a few words, since a verdict over such a run is none.
DID_NOT_FINISH = "Did not finish"

#: The undecided reading as a listing line says it: the glossary's word
#: (:data:`~threetears.evals.analysis.style.UNDECIDED_TERM`), capitalised.
_UNDECIDED = UNDECIDED_TERM.capitalize()


def _outcome(readings: CampaignReadings, arms: Sequence[CampaignArm]) -> str:
    """What the readings show in a few words (:attr:`CampaignLine.outcome_short`), from their structure alone: the
    answer first, then the warnings of the arms the answer names as a qualifier, never in its place."""
    printed = {arm.variant_key: arm.short_name or arm.label for arm in arms}
    labels = {s.arm: s.arm_label for s in readings.floors}
    labels |= {s.arm: s.arm_label for s in readings.bars}
    labels |= {s.arm: s.arm_label for s in readings.readings}
    labels |= {s.arm: s.arm_label for s in readings.measures}
    for pair in readings.pairs:
        labels |= {pair.first: pair.first_label, pair.second: pair.second_label}

    def named(key: str) -> str:
        return printed.get(key, labels.get(key, key))

    def qualified(answer: str, subjects: set[str], *, name: bool = False) -> str:
        """``answer`` with the floors its subject arms broke and the bars they miss, floors first."""
        floors = [s for s in readings.broken_floors() if s.arm in subjects]
        bars = [s for s in readings.missed_bars() if s.arm in subjects]
        floor_arms, bar_arms = {s.arm for s in floors}, {s.arm for s in bars}
        if not floors and not bars:
            return answer
        if len(subjects) == 1 or (name and len({*floor_arms, *bar_arms}) == 1):
            who = f"{named(next(iter({*floor_arms, *bar_arms})))} " if name else ""
            phrases = [f"{who}broke a floor"] if floors else []
            phrases += [f"{'' if phrases else who}missed a bar"] if bars else []
        else:
            phrases = [f"{len(floor_arms)} broke a floor"] if floors else []
            phrases += [f"{len(bar_arms)} missed a bar"] if bars else []
        full = f"{answer}, {' and '.join(phrases)}"
        if len(full) <= OUTCOME_SHORT_CHARS:
            return full
        warnings = len(floors) + len(bars)
        return f"{answer}, {warnings} warning{'s' if warnings != 1 else ''}"

    if readings.kind == "measurement":
        if not readings.measures:
            return "No readings yet"
        return qualified(
            "Measured",
            {*(s.arm for s in readings.broken_floors()), *(s.arm for s in readings.missed_bars())},
            name=True,
        )
    if readings.kind == "choice":
        if not readings.pairs:
            return "No readings yet"
        ahead = {pair.ahead for pair in readings.pairs if pair.ahead is not None}
        behind = {
            pair.second if pair.ahead == pair.first else pair.first for pair in readings.pairs if pair.ahead is not None
        }
        if len(leaders := ahead - behind) == 1:
            return qualified(f"{named(next(iter(leaders)))} ahead", leaders)
        return "Arms differ" if ahead else _UNDECIDED
    if not readings.readings:
        return "No readings yet"
    better = list(dict.fromkeys(row.arm for row in readings.readings if row.reading == "better"))
    if not better:
        # Nothing separated is an open question, never "no candidate improved": that reads as a decided no.
        shown = {row.reading for row in readings.readings}
        return _UNDECIDED if "unclear" in shown and "worse" not in shown else "No candidate improved"
    answer = f"{named(better[0])} improved" if len(better) == 1 else f"{len(better)} candidates improved"
    return qualified(answer, set(better))


def _recommended(key: str | None, campaign: EvalCampaign, evidence: ListedEvidence | None) -> str:
    """What a report recommends in a few words: the arm its recommended variant is (:func:`_named_arm`, by key
    alone), or ``No call``. Evidence this build cannot read (None) names no arm the campaign does not declare; the
    line's report says it needs regeneration."""
    if key is None:
        return "No call"
    return _named_arm(key, None, campaign, evidence) or "No call"


def _refuse_long_name(name: str) -> None:
    """Refuse a campaign name over :data:`CAMPAIGN_NAME_CHARS`, saying where its detail goes.

    :raises ValidationFailedError: The name is longer than the cap.
    """
    if len(name) > CAMPAIGN_NAME_CHARS:
        raise ValidationFailedError(
            f"a campaign's name is at most {CAMPAIGN_NAME_CHARS} characters; this one is {len(name)}",
            remedy=CAMPAIGN_NAME_REMEDY,
            parameters=("name",),
        )


def _whole_question(question: str) -> str:
    """A question as a listing line holds it (:attr:`CampaignLine.question_short`): whole, its spaces collapsed, where
    it fits in :data:`QUESTION_SHORT_CHARS` characters; else nothing, never a cut."""
    text = " ".join(question.split())
    return text if len(text) <= QUESTION_SHORT_CHARS else ""


#: How a draft is listed: its own headline, marked, so no reader takes it for a report its editor passed.
DRAFT_HEADLINE = "Draft: {headline}"


def _with_report(
    host: EvalHost,
    line: CampaignLine,
    held: _HeldAnalysis,
    campaign: EvalCampaign,
    attempt: EvalAnalysisAttempt | None,
) -> CampaignLine:
    """The line with its reported analysis: what it says, what code reads of it, whether it needs regeneration, and
    its cost, all off what a listing keeps of it.

    Its headline is the stored document's own, its figure keys written out, where the document reads, a draft's
    marked (:data:`DRAFT_HEADLINE`); else code's verdict, and the regenerate line where the evidence does not read.
    Code's warnings and timing caveats are listed beside it, never in it."""
    listed = _analysis_line(host, held, campaign)
    evidence, lead = held.listed.evidence, held.lead
    headline, unread = _headline(held, listed)
    why = listed.needs_regeneration
    if why is None and unread is not None:
        why = f"{NO_LONGER_READS} ({unread})"
    # What moved since the report was written, decided by the one rule the page reads too (evidence_moved).
    moved = (
        moved_since(
            host.storage,
            campaign,
            ReportRuns(held=evidence.runs_held, unfinished=evidence.runs_unfinished, stopped=evidence.stopped),
        )
        if evidence is not None
        else None
    )
    if why is None and moved is not None and moved.runs_moved:
        why = "the campaign holds other runs than the report was written over; generate it again (analysis_generate)"
    # Written over a run that did not finish. While that run still stands unfinished the line says so; once every such
    # run has finished or left the campaign, the report's frozen evidence is no longer the campaign's, and the line
    # says to generate it again, never that a run now finished did not finish.
    stopped = lead is not None and lead.stopped
    finished_since = stopped and moved is not None and moved.finished_since
    if finished_since:
        if why is None:
            why = FINISHED_SINCE
        headline = f"Needs regeneration: {FINISHED_SINCE}"
    caveats = list(lead.caveats) if lead is not None else []
    report = CampaignLineReport(
        analysis_id=held.head.id,
        headline=headline,
        caveats=caveats,
        why_regenerate=why,
        generated_at=listed.generated_at,
        generator_model=listed.generator_model,
        cost_usd=attempt.token_cost if attempt is not None and attempt.unpriced_calls == 0 else None,
        unpriced_calls=attempt.unpriced_calls if attempt is not None else 0,
        draft=listed.draft,
    )
    return line.model_copy(
        update={
            "report_state": "written" if why is None else "needs_regeneration",
            "report": report,
            "outcome_short": (
                # No reading of the evidence in a few words where a run did not finish: the headline says what stopped it.
                None
                if finished_since
                else DID_NOT_FINISH
                if stopped
                else evidence.outcome
                if evidence is not None
                else None
            ),
            # A person's recorded call stands. A report written over a run that did not finish recommends no arm a
            # row may lead with: its recommendation was drawn from the results recorded before the run stopped.
            "verdict_short": line.verdict_short
            or _drafted(
                "No call" if stopped else _recommended(held.head.recommended_variant_key, campaign, evidence), report
            ),
        }
    )


def _drafted(verdict: str, report: CampaignLineReport) -> str:
    """A report's short verdict as the listing row leads with it: a draft's marked as its headline is
    (:data:`DRAFT_HEADLINE`), so no row reads a draft's recommendation as a report its editor passed. A recorded call is
    the person's, never marked."""
    return DRAFT_HEADLINE.format(headline=verdict) if report.draft else verdict


def _headline(held: _HeldAnalysis, line: AnalysisLine) -> tuple[str, str | None]:
    """What a listed report says in one line, and why its document no longer reads where it was found not to.

    Its stored document's headline, every figure key written out
    (:func:`~threetears.evals.analysis.report.doc_page.store.stored_headline`), a draft's marked (:data:`DRAFT_HEADLINE`),
    where the document and the evidence read; else code's verdict alone, or the regenerate line where the evidence
    does not read. A headline whose snapshot does not read is listed by code's verdict, never by its braces, and why
    is returned, so the line says to regenerate as the report read does."""
    lead, doc = held.lead, held.doc
    if lead is None:
        return line.verdict, None
    if doc is None or lead.stopped:
        # Written over a run that did not finish: listed by what stopped it, in code's words, never by the headline a
        # writer drew from the results recorded before it stopped.
        return lead.verdict, None
    if doc.headline is None:
        return lead.verdict, doc.headline_unread
    return (DRAFT_HEADLINE.format(headline=doc.headline) if doc.draft else doc.headline), None


def _runs_title(campaign: EvalCampaign, runs: Sequence[EvalRun]) -> str:
    """A campaign's title read off its runs (:func:`campaign_title`): their candidate models, how many variants they
    ran (a model and a lever map each, so a sweep of each of two models reads as one), and whether they are judges."""
    return campaign_title(
        campaign,
        candidate_models=sorted({run.candidate_model for run in runs}),
        variants=len(
            {(run.candidate_model, json.dumps(run.variant_levers, sort_keys=True, default=str)) for run in runs}
        ),
        judges=any(run.candidate_kind == JUDGE_KIND for run in runs),
    )


def _title_runs(host: EvalHost, campaign: EvalCampaign) -> list[EvalRun]:
    """The runs a title names: a campaign's own where it declares no arm, else none. Read without the payload the host
    leaves out of its listings."""
    if campaign.named_arms:
        return []
    return host.storage.load_eval_runs(campaign.run_ids, campaign.scope_id, elide_payload=host.profile.listing_elisions)


def _line_title(host: EvalHost, campaign: EvalCampaign, evidence: ListedEvidence | None) -> str:
    """A listed campaign's title: its declared arms'; else, for a campaign declaring none, the arms its report
    resolved, as its page and analysis line are titled, where its report reads, and its runs' candidate models where it
    does not. A judge campaign counts its judges either way (``N judges``), never naming them from a report."""
    if campaign.named_arms:
        return campaign_title(campaign)
    runs = _title_runs(host, campaign)
    if evidence is None or any(run.candidate_kind == JUDGE_KIND for run in runs):
        return _runs_title(campaign, runs)
    return named_title(
        campaign.name,
        control=[arm.said for arm in evidence.arms if arm.role == "control"],
        candidates=[arm.said for arm in evidence.arms if arm.role != "control"],
        aspects=[(aspect.label, aspect.short_name) for aspect in campaign.aspects],
    )


def _listed(host: EvalHost, campaign: EvalCampaign) -> CampaignLine:
    """One campaign's line (:func:`_campaign_lines`). The declared campaigns holding its runs are read only where it is
    exploratory, the one kind that feeds another, so a write of a declared one reads no other campaign."""
    holders = (
        host.storage.declared_campaigns_holding(campaign.run_ids, campaign.scope_id) if campaign.exploratory else []
    )
    (line,) = _campaign_lines(host, [campaign], campaign.scope_id, holders)
    return line


def _campaign_lines(
    host: EvalHost, campaigns: Sequence[EvalCampaign], scope_id: str, holders: list[EvalCampaign]
) -> list[CampaignLine]:
    """Each campaign's whole line, in the order given: its title, declared fields, report, and the declared campaigns
    it feeds.

    What the reports say is read once for all of them, without their evidence (:func:`_held_analyses`), and so are the
    attempts that stored them. A campaign's runs are read only where it declares no arm, whose title names their
    candidate models or counts its judges. ``holders`` are the declared campaigns of the scope holding a run of an
    exploratory one (:meth:`~threetears.evals.kernel.EvalStorage.declared_campaigns_holding`)."""
    heads = host.storage.reported_analysis_heads([campaign.id for campaign in campaigns], scope_id)
    held = {one.head.campaign_id: one for one in _held_analyses(host, list(heads.values()), scope_id)}
    attempts = host.storage.load_attempts_storing([one.head.id for one in held.values()], scope_id)
    lines = []
    for campaign in campaigns:
        line = _campaign_line(campaign)
        report = held.get(campaign.id)
        evidence = report.listed.evidence if report is not None else None
        if campaign.call is not None:
            line = line.model_copy(update={"verdict_short": _decided(campaign.call, campaign, evidence, host.profile)})
        if report is not None:
            line = _with_report(host, line, report, campaign, attempts.get(report.head.id))
        feeds = _feeds(campaign, holders) if campaign.exploratory else []
        lines.append(line.model_copy(update={"feeds": feeds, "title": _line_title(host, campaign, evidence)}))
    return lines


def _feeds(campaign: EvalCampaign, campaigns: list[EvalCampaign]) -> list[str]:
    """The declared campaigns holding any of an exploratory campaign's runs, oldest first."""
    runs = set(campaign.run_ids)
    held = [
        other for other in campaigns if other.id != campaign.id and not other.exploratory and runs & set(other.run_ids)
    ]
    return [other.id for other in sorted(held, key=lambda other: (other.created_at, other.id))]


def campaigns_list_after(archived: bool | None, cursor: str | None) -> tuple[Any, str] | None:
    """The place ``cursor`` names in :func:`campaigns_list`'s order under ``archived``; ``None`` for the first page.
    :func:`campaigns_list`'s rule over its cursor, which ``campaigns_list``'s parameters hold too: it reads nothing.

    :raises ValidationFailedError: The cursor does not decode, came from another listing, or was read with another
        ``archived`` (:func:`~threetears.evals.kernel.list_pages.decode_list_cursor`).
    """
    return None if cursor is None else decode_list_cursor("campaigns_list", {"archived": archived}, cursor)


def campaigns_list(
    host: EvalHost,
    scope_id: str,
    *,
    archived: bool | None = None,
    cursor: str | None = None,
    limit: int = LIST_PAGE_SIZE,
) -> CampaignListing:
    """One page of the scope's campaigns, newest first, and the next page's cursor.

    :param host: The host whose store is read.
    :param scope_id: The scope.
    :param archived: Only archived (``True``) or only active (``False``) campaigns; ``None`` for both. A predicate of
        the store's read, so every page is full but the last.
    :param cursor: The ``next`` of the page before; ``None`` reads the first page.
    :param limit: The campaigns a page reads, 1 to :data:`~threetears.evals.kernel.list_pages.LIST_PAGE_MAX`.
    :return: The page: each campaign with its question, declared arms, recorded call, its report's state, headline
        and cost, and the declared campaigns an exploratory one feeds, read among every campaign of the scope,
        archived or not, on any page. One read of the page's campaigns, one of their reported analyses without the
        evidence frozen in them, one of the attempts that stored those and two of which of their documents and
        snapshots are still stored, whatever the page's size; where the page holds an exploratory
        campaign, one of the scope's campaigns, for the declared ones holding its runs
        (:meth:`~threetears.evals.kernel.EvalStorage.declared_campaigns_holding`); and for each campaign declaring no
        arm, one read of its runs, which its title names. An analysis stored before a listing's words were kept with
        it is read whole, once (:mod:`~threetears.evals.ops.analysis_listed`). One that does not read back (a bundle
        of another shape, a corrupt record) lists its report as needing regeneration, with why, and fails nothing
        else.
    :raises ValidationFailedError: ``cursor`` is not one ``campaigns_list`` returned, or ``limit`` is out of range.
    """
    page: CampaignsPage = host.storage.list_campaigns_page(
        scope_id,
        limit=check_page_limit(limit),
        after=campaigns_list_after(archived, cursor),
        archived=archived,
    )
    explored = [run_id for campaign in page.campaigns if campaign.exploratory for run_id in campaign.run_ids]
    holders = host.storage.declared_campaigns_holding(explored, scope_id)
    return CampaignListing(
        campaigns=_campaign_lines(host, page.campaigns, scope_id, holders),
        next=None if page.after is None else encode_list_cursor("campaigns_list", {"archived": archived}, *page.after),
    )


def refuse_a_definition_of_no_aspect(aspects: Sequence[object], aspects_from: Sequence[object]) -> None:
    """Refuse a definition naming no aspect and adopting none: :func:`campaign_create`'s rule over its arguments
    (:func:`~threetears.evals.analysis.create_campaign`), which ``campaign_create``'s parameters hold too.

    :raises ValidationFailedError: Both are empty.
    """
    refuse_a_campaign_of_no_aspect(named=bool(aspects), adopted=bool(aspects_from))


def campaign_create(host: EvalHost, definition: CampaignDefinition, scope_id: str, *, created_by: str) -> CampaignLine:
    """Create a campaign, over runs already in the scope or before any, declared as it is created when the definition
    says so.

    :param host: The host whose store the campaign is written to.
    :param definition: What the campaign is.
    :param scope_id: The scope it lives in, with its runs.
    :param created_by: Who is creating it, as the calling surface knows them.
    :return: The campaign as created.
    :raises NotFoundError: A campaign it adopts from, or a template an aspect names, is not in the scope.
    :raises ValidationFailedError: The definition declares neither a design nor ``exploratory``, or both; fails
        campaign validation; holds a run outside the scope or in two aspects; declares an aspect without a margin, or
        a design this host cannot honour; names an arm from runs no aspect holds, or that carry two keys; or by
        coordinates that are not one declared level of every axis; or holds a run of no arm it declares.
    :raises StorageError: The campaign failed to persist.
    """
    _refuse_long_name(definition.name)
    campaign = create_campaign(
        host.storage,
        definition.model_dump(exclude={"aspects_from", "exploratory"}),
        scope_id=scope_id,
        created_by=created_by,
        profile=host.profile,
        exploratory=definition.exploratory,
        aspects_from=definition.aspects_from,
    )
    return _listed(host, campaign)


def campaign_update_writes(changes: CampaignChanges) -> tuple[dict[str, Any], bool]:
    """What an update of a campaign writes: each field the caller set but the exploratory flag and the control, a
    null one left as stored; and whether it clears the control (``control_from_run_id`` set to null).

    :param changes: The update.
    :return: The fields, as :func:`~threetears.evals.analysis.update_campaign` takes them, and whether it clears.
    """
    written = changes.model_fields_set - {"exploratory", "control_from_run_id"}
    updates = {name: value for name, value in changes.model_dump(include=written).items() if value is not None}
    return updates, "control_from_run_id" in changes.model_fields_set and changes.control_from_run_id is None


def refuse_an_unsayable_change(changes: CampaignChanges) -> None:
    """Refuse an update its arguments alone show cannot be made: :func:`campaign_update`'s rule over them, which
    ``campaign_update``'s parameters hold too.

    :raises ValidationFailedError: Nothing to change; or two changes that exclude each other
        (:func:`~threetears.evals.analysis.update_campaign`).
    """
    updates, clear_control = campaign_update_writes(changes)
    refuse_an_update_said_wrong(updates, control_from_run_id=changes.control_from_run_id, clear_control=clear_control)


def campaign_update(
    host: EvalHost, campaign_id: str, changes: CampaignChanges, scope_id: str, *, updated_by: str
) -> CampaignLine:
    """Amend a campaign's name, description, declaration or control — declaring a design on an exploratory one included.

    Only the fields the caller set are written (:attr:`CampaignChanges.model_fields_set`), so an omitted field is left
    as stored, and an omitted ``control_from_run_id`` leaves the control alone while a null one clears it. The
    declaration and its control are written together, so a refused designation leaves the declaration as it was.

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param changes: What to change.
    :param scope_id: The scope it lives in.
    :param updated_by: Who is amending it, as the calling surface knows them; recorded on a declaration this writes.
    :return: The campaign as persisted.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ConflictError: The campaign holds a run, and the change writes its declaration or re-points or clears its
        control.
    :raises ValidationFailedError: No field is set; a design this host cannot honour, an aspect with runs or with no
        margin; a withdrawal without ``exploratory``, or ``exploratory`` beside a design; ``arms`` on a declared
        campaign holding a run, or naming a control on an exploratory one; or a control run on an exploratory campaign or that the campaign does not hold.
    :raises LeverCoordinateError: The control run recorded no lever map, and the host's variant map disagrees with
        its own registry — whether or not the run has results.
    :raises StorageError: The write failed.
    """
    if changes.name is not None:
        _refuse_long_name(changes.name)
    updates, clear_control = campaign_update_writes(changes)
    campaign = update_campaign(
        host.storage,
        campaign_id,
        scope_id,
        updates,
        updated_by=updated_by,
        profile=host.profile,
        exploratory=changes.exploratory,
        control_from_run_id=changes.control_from_run_id,
        clear_control=clear_control,
    )
    return _listed(host, campaign)


def _refuse_no_runs(run_ids: list[str], verb: str) -> None:
    """Refuse a membership change naming no run: it would write the campaign and change nothing."""
    if not run_ids:
        raise ValidationFailedError(f"no run was named to {verb}", remedy=f"name the runs by id ({FIND_RUN})")


def campaign_runs_add(
    host: EvalHost, campaign_id: str, run_ids: list[str], scope_id: str, *, aspect: str | None = None
) -> CampaignLine:
    """Put runs in a campaign's aspect — runs launched after it was created, or a run first measured on its own.

    Each run joins ``aspect``, or, when it is None, the one aspect gathered on the template it ran
    (:func:`~threetears.evals.analysis.add_runs_to_campaign`). A run already in that aspect is not added twice (one on
    no arm of a campaign that declares its arms by coordinates joins its arm), and a run outside the scope, or held by another aspect, is refused, all-or-nothing, as at creation.

    :param host: The host whose store holds the campaign and the runs.
    :param campaign_id: The campaign.
    :param run_ids: The runs to add.
    :param scope_id: The scope they all live in.
    :param aspect: The aspect they join, by label; None routes each by its template.
    :return: The campaign as persisted.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ValidationFailedError: No run is named; the aspect is not the campaign's; a run does not exist in the
        scope, is held by another aspect, or ran a template no aspect or several aspects are gathered on; or, where
        the campaign declares its arms by coordinates, a run is at no arm's levels, or carries another stack than its
        arm's first run.
    :raises StorageError: The write failed.
    """
    _refuse_no_runs(run_ids, "add")
    return _listed(
        host,
        add_runs_to_campaign(host.storage, campaign_id, scope_id, run_ids, profile=host.profile, aspect=aspect),
    )


def campaign_runs_remove(
    host: EvalHost, campaign_id: str, run_ids: list[str], scope_id: str, *, aspect: str | None = None
) -> CampaignLine:
    """Take runs out of a campaign — membership only: the runs and their results stay, in any other campaign too.

    A run the campaign (or the named aspect) does not hold is refused, all-or-nothing
    (:func:`~threetears.evals.analysis.campaigns.remove_runs_from_campaign`). An arm is a variant, not a run, so removing the
    run it was named from leaves it named; where no remaining run carries it, the report says the arm is unobserved.

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param run_ids: The runs to take out; every one must be in the campaign.
    :param scope_id: The scope it lives in.
    :param aspect: The aspect holding them, by label; None takes each from wherever it is held.
    :return: The campaign as persisted.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ValidationFailedError: No run is named, or one is not in the campaign (or the aspect); nothing was removed.
    :raises StorageError: The write failed.
    """
    _refuse_no_runs(run_ids, "remove")
    return _listed(host, remove_runs_from_campaign(host.storage, campaign_id, scope_id, run_ids, aspect=aspect))


class CampaignCallLine(EvalBaseModel):
    """The call a person recorded on a campaign, as stored."""

    campaign_id: str
    call: CampaignCall


def refuse_a_misnamed_decider(
    made_by: Maker | None,
    person: str | None,
    model: str | None,
    on_behalf_of: str | None,
    *,
    what: Literal["call", "disposition"],
) -> None:
    """Refuse a decision that names someone it does not say made it: :func:`campaign_record`'s and
    :func:`campaign_disposition`'s rule, which their actions' parameters hold too.

    :param made_by: A person or a model; None says neither.
    :param person: The person named.
    :param model: The model named.
    :param on_behalf_of: Whom a model is named as deciding for.
    :param what: The decision, as the refusal words it.
    :raises ValidationFailedError: ``person`` is named exactly when ``made_by`` is not ``person``; ``model`` exactly
        when it is not ``model``; or ``on_behalf_of`` on what no model made.
    """
    if (made_by == "person") != (person is not None):
        raise ValidationFailedError(
            f"a person's {what} names the person, and only a person's {what} names one",
            remedy=f"record a person's {what} with person=<who decided>, or a model's with model=<its id>",
        )
    refuse_a_misnamed_maker(made_by, model, on_behalf_of, what=what)


def campaign_record(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    arm: str,
    called_by: str,
    reason: str = "",
    floors_overridden: list[str] | None = None,
    bars_overridden: list[OverriddenBar] | None = None,
    analysis_id: str | None = None,
    made_by: Maker | None = None,
    person: str | None = None,
    model: str | None = None,
    on_behalf_of: str | None = None,
) -> CampaignCallLine:
    """Record a call on a campaign — the arm decided, why, who made it, and each broken floor and missed bar it
    overrides.

    **Who made it.** A person's call (``made_by="person"``) is recorded only when the host attests the caller for
    that person (``EvalHost.attests_person``, the check a person's blind-read answer and rating pass), and is stored
    under the host's name for them; without the host's word it is refused (403) and nothing is written. A model's call
    (``made_by="model"``) names its model, and whom it acted for where it did, and needs no attestation. A call that
    says neither is stored as before and reads as not recorded, never as a person's.

    Read against code's readings of the evidence as it stands, never a memo's words
    (:func:`~threetears.evals.analysis.service.record_campaign_call`): an arm with a broken floor or a missed bar is recorded
    only when the call names each one as overridden, and an override of one the arm did not break or miss is refused.
    A new call replaces the earlier one.

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param arm: The decided arm, by the label its page shows or by its variant key.
    :param called_by: Who made the call, as the calling surface knows them.
    :param reason: Why, in the decider's words.
    :param floors_overridden: The key of each broken floor the call overrides.
    :param bars_overridden: Each missed bar the call overrides, by aspect and measure.
    :param analysis_id: The analysis whose memo the call was made over; None for code's readings alone.
    :param made_by: A person or a model; None records neither.
    :param person: Whose call it is, a person's call only, in the caller's spelling.
    :param model: The model that made a model's call, by id.
    :param on_behalf_of: Who a model made its call for.
    :return: The call as stored.
    :raises EvalServiceError: Status 403: a person's call the host does not attest the caller for; nothing is
        written.
    :raises NotFoundError: No campaign with that id in the scope, or no such analysis.
    :raises ValidationFailedError: See :func:`~threetears.evals.analysis.service.record_campaign_call`.
    :raises ConflictError: The campaign changed while its readings were read.
    """
    refuse_a_misnamed_decider(made_by, person, model, on_behalf_of, what="call")
    if made_by == "person":
        assert person is not None
        called_by = attested_person(
            host,
            scope_id=scope_id,
            collected_by=called_by,
            person=person,
            operation=CAMPAIGN_RECORD_ACTION,
            what="campaign call",
            unchecked_remedy=(
                "record the call as a model's (made_by=model, model=<its id>, on_behalf_of=<who it acted for>); a "
                "host that relays people's calls is built with attests_person=<its check>"
            ),
            refused_remedy="record the call as a caller the host attests for that person, or as a model's",
        )
    campaign = record_campaign_call(
        host,
        campaign_id,
        scope_id,
        arm=arm,
        called_by=called_by,
        reason=reason,
        floors_overridden=floors_overridden or (),
        bars_overridden=bars_overridden or (),
        analysis_id=analysis_id,
        made_by=made_by,
        model=model,
        on_behalf_of=on_behalf_of,
    )
    assert campaign.call is not None  # just recorded and re-read
    return CampaignCallLine(campaign_id=campaign.id, call=campaign.call)


class ArmDispositionLine(EvalBaseModel):
    """What was decided about one arm of a campaign, as stored."""

    campaign_id: str
    disposition: ArmDisposition


def campaign_disposition(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    arm: str,
    disposition: Disposition,
    reason: str,
    decided_by: str,
    analysis_id: str | None = None,
    made_by: Maker | None = None,
    person: str | None = None,
    model: str | None = None,
    on_behalf_of: str | None = None,
) -> ArmDispositionLine:
    """Record what was decided about one arm of a campaign — advanced, not advanced or stopped — why, and who decided.

    **Who decided** is attested as a call's is (:func:`campaign_record`): a person's disposition
    (``made_by="person"``) is recorded only when the host attests the caller for that person, under the host's name
    for them, and is refused (403) otherwise with nothing written; a model's names its model, and whom it acted for
    where it did; one that says neither reads as not recorded, never as a person's.

    The arm stays in every reading; the disposition is printed beside it, and flagged on every page once runs join or
    the evidence's fingerprint moves after it (:func:`~threetears.evals.analysis.service.record_arm_disposition`). A
    new disposition on an arm replaces that arm's earlier one and leaves the others'.

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param arm: The arm, by the label its page shows or by its variant key.
    :param disposition: ``advanced``, ``not_advanced`` or ``stopped``.
    :param reason: Why, in the decider's words; required.
    :param decided_by: Who decided, as the calling surface knows them.
    :param analysis_id: The analysis whose report the decision was made over; None for code's readings alone.
    :param made_by: A person or a model; None records neither.
    :param person: Whose decision it is, a person's only, in the caller's spelling.
    :param model: The model that decided, by id.
    :param on_behalf_of: Who a model decided for.
    :return: The disposition as stored.
    :raises EvalServiceError: Status 403: a person's disposition the host does not attest the caller for; nothing is
        written.
    :raises NotFoundError: No campaign with that id in the scope, or no such analysis.
    :raises ValidationFailedError: See :func:`~threetears.evals.analysis.service.record_arm_disposition`.
    :raises ConflictError: The campaign changed while its readings were read.
    """
    refuse_a_misnamed_decider(made_by, person, model, on_behalf_of, what="disposition")
    if made_by == "person":
        assert person is not None
        decided_by = attested_person(
            host,
            scope_id=scope_id,
            collected_by=decided_by,
            person=person,
            operation=CAMPAIGN_DISPOSITION_ACTION,
            what="arm disposition",
            unchecked_remedy=(
                "record the disposition as a model's (made_by=model, model=<its id>, on_behalf_of=<who it acted "
                "for>); a host that relays people's decisions is built with attests_person=<its check>"
            ),
            refused_remedy="record the disposition as a caller the host attests for that person, or as a model's",
        )
    recorded = record_arm_disposition(
        host,
        campaign_id,
        scope_id,
        arm=arm,
        disposition=disposition,
        reason=reason,
        decided_by=decided_by,
        analysis_id=analysis_id,
        made_by=made_by,
        model=model,
        on_behalf_of=on_behalf_of,
    )
    return ArmDispositionLine(campaign_id=campaign_id, disposition=recorded)


def campaign_archive(host: EvalHost, campaign_id: str, scope_id: str, *, archived: bool) -> CampaignLine:
    """Archive or restore a campaign — retired from listings, nothing destroyed.

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param archived: ``True`` retires it, ``False`` restores it.
    :return: The campaign as persisted.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises StorageError: The write failed.
    """
    return _listed(host, set_campaign_archived(host.storage, campaign_id, scope_id, archived=archived))


class _HeldAnalysis(NamedTuple):
    """A stored analysis as a listing reads it: its head, what is kept of its evidence, its report document's words
    where the document reads, else why it does not (both None for a retired writer's, which links none), and why the
    analysis itself does not read, in which case nothing is said of its evidence or its document, and neither is read;
    None where it reads."""

    head: AnalysisHead
    listed: ListedAnalysis
    doc: ListedReportDoc | None
    unread: str | None
    refused: str | None

    @property
    def lead(self) -> ListedEvidence | None:
        """The evidence where code writes a verdict over it and this build reads its shape; None otherwise."""
        evidence = self.listed.evidence
        return evidence if evidence is not None and evidence.refused is None else None


def _held_analyses(host: EvalHost, rows: Sequence[Mapping[str, Any]], scope_id: str) -> list[_HeldAnalysis]:
    """The analyses a listing names, in the order given, each with what is kept of its evidence.

    No evidence is read for one that keeps it (:func:`~threetears.evals.ops.analysis_listed.kept_listed`). One that does
    not is read whole here, alone, and keeps it before the next is read, so a listing the store stops part-way leaves
    the next one less to read. One deleted since its head was read is left out.

    One found not to read (a version this build refuses, which its head says; a field it does not know or parts that do
    not join, met in reading it whole) says why in its own line and stops no other from being listed. Nothing is kept
    of it: another build may read it.
    """
    heads = [AnalysisHead.of_row(row) for row in rows]
    refused = {head.id: _of_another_version(head) for head in heads if head.another_version}
    kept = {head.id: NOTHING_LISTED if head.id in refused else kept_listed(head) for head in heads}
    unkept = [analysis_id for analysis_id, listed in kept.items() if listed is None]
    for analysis_id in unkept:
        try:
            analysis = host.storage.load_analysis(analysis_id, scope_id)
        except (ValidationError, UnreadableRecordError) as unreadable:
            # NOSILENT: its line names it and why in needs_regeneration, where an operator reads it.
            refused[analysis_id] = _analysis_refused(analysis_id, unreadable)
            kept[analysis_id] = NOTHING_LISTED
            continue
        if analysis is not None:
            kept[analysis_id] = _keep_listed(host, analysis)
    found = [(head, listed) for head in heads if (listed := kept[head.id]) is not None]
    docs, snapshots = host.storage.report_docs_standing(
        {
            head.report_doc_id: listed.doc.snapshot_id
            for head, listed in found
            if head.report_doc_id is not None and listed.doc is not None
        },
        scope_id,
    )
    held = []
    for head, listed in found:
        kept_doc = doc = listed.doc
        unread: str | None = None
        if listed.another_shape(head.id) is not None:
            # Evidence of a shape this build does not read says nothing here, whatever an earlier build kept of it.
            listed = listed.model_copy(update={"evidence": None, "corrupt": None})
        if head.report_doc_id is not None and head.id not in refused:
            if kept_doc is None or docs.get(head.report_doc_id, REPORT_DOC_SCHEMA_VERSION) != REPORT_DOC_SCHEMA_VERSION:
                doc, unread = _read_report_doc(host, head.report_doc_id, scope_id)
            elif head.report_doc_id not in docs:
                doc, unread = None, _deleted_apart(head.report_doc_id)
            elif kept_doc.snapshot_id not in snapshots:
                doc, unread = None, _snapshot_gone(head.report_doc_id, kept_doc.snapshot_id)
        held.append(_HeldAnalysis(head=head, listed=listed, doc=doc, unread=unread, refused=refused.get(head.id)))
    return held


#: What to do about a stored analysis this build does not read, as its line says it.
_ANOTHER_BUILDS: Final = (
    "read it on the build that stored it if that is a newer one, else generate the analysis again (analysis_generate)"
)


def _of_another_version(head: AnalysisHead) -> str:
    """Why an analysis stating a version this build refuses does not read, and what to do, as its line says it."""
    return (
        f"analysis {head.id} does not read under this build (its schema_version is {head.schema_version}, where this "
        f"build reads {REGENERABLE_SCHEMA_VERSION}); {_ANOTHER_BUILDS}"
    )


def _analysis_refused(analysis_id: str, unreadable: ValidationError | UnreadableRecordError) -> str:
    """Why a stored analysis read whole does not read, and what to do, as its line says it: the first fault the model
    found and how many there are, or that its parts do not join."""
    if isinstance(unreadable, UnreadableRecordError):
        return f"{unreadable.message}; generate the analysis again (analysis_generate)"
    first = unreadable.errors(include_url=False, include_input=False)[0]
    where = ".".join(str(part) for part in first["loc"]) or "the document"
    return (
        f"analysis {analysis_id} does not read under this build ({where}: {first['msg']}; "
        f"{unreadable.error_count()} fault(s)); {_ANOTHER_BUILDS}"
    )


def _keep_listed(host: EvalHost, analysis: EvalAnalysis) -> ListedAnalysis:
    """Work out what a listing says of an analysis from its whole evidence, and keep it with the analysis, so the next
    listing reads none of it. Blocking.

    A store that refuses the write costs the next listing the same whole read, never this one its answer: it is
    recorded and the words are returned."""
    listed = _listed_analysis(host, analysis)
    try:
        host.storage.keep_analysis_listed(analysis.id, analysis.scope_id, listed.to_dict())
    except StorageError as unkept:
        contain(
            unkept,
            log=log,
            what=f"eval.analysis_listed analysis={analysis.id}: what a listing says of it was not kept, so the next "
            "listing reads the whole analysis again",
        )
    return listed


def _listed_analysis(host: EvalHost, analysis: EvalAnalysis) -> ListedAnalysis:
    """What a listing says of an analysis (:class:`~threetears.evals.ops.analysis_listed.ListedAnalysis`), read off its
    whole evidence, whose frozen bundle is put back together once, and its report document."""
    read = _frozen(analysis)
    frozen = read.bundle
    shapes = [held.bundle.get("schema_version") for held in analysis.aspects]
    campaign_shape = analysis.campaign_bundle.get("schema_version")
    # `levels_unavailable` set, even to an empty reason, is the admission; None is a describable arm.
    index = {entry.variant_key: entry for aspect in analysis.aspects for entry in aspect.variant_index}
    unavailable = [entry.levels_unavailable for entry in index.values() if entry.levels_unavailable is not None]
    listed = ListedAnalysis(
        bundle_shapes=[shape if isinstance(shape, int) else None for shape in shapes],
        campaign_shape=campaign_shape if isinstance(campaign_shape, int) else None,
        campaign_reads="readings" in analysis.campaign_bundle,
        evidence=_listed_evidence(analysis, frozen) if frozen is not None else None,
        corrupt=None,
        arms=len(index),
        undescribable_arms=len(unavailable),
        undescribable_reasons=sorted({reason for reason in unavailable if reason}),
        doc=(
            _read_report_doc(host, analysis.report_doc_id, analysis.scope_id)[0]
            if analysis.report_doc_id is not None
            else None
        ),
    )
    if frozen is None and listed.another_shape(analysis.id) is None:
        return listed.model_copy(update={"corrupt": read.unreadable})
    return listed


def _listed_evidence(analysis: EvalAnalysis, frozen: CampaignBundle) -> ListedEvidence:
    """What an analysis's evidence says in the few words a listing shows, over the bundle put back together."""
    lead, refused = AnalysisLead(caveats=[], verdict=""), None
    try:
        lead = analysis_lead(analysis, bundle=frozen)
    except RefusedInput as unreadable:
        # NOSILENT: the line names it and the regeneration in needs_regeneration.
        refused = regenerate_words(unreadable)
    arms, given = _reader_arms(frozen), {arm.label for arm in frozen.declaration.arms}
    runs = runs_read(analysis.observation_refs, frozen)
    return ListedEvidence(
        title=declared_title(
            frozen.name,
            arms,
            [(bundle.aspect, bundle.short_name) for bundle in frozen.aspects],
            given=given,
            declared=frozen.lever_names,
        ),
        verdict=lead.verdict,
        caveats=lead.caveats,
        stopped=runs.stopped,
        refused=refused,
        outcome=_outcome(frozen.readings, arms),
        arms=[
            ListedArm(
                label=arm.label,
                role=arm.role,
                said=title_arm_name(arm, given, frozen.lever_names),
                keys=sorted(frozen.arm_keys(arm)),
            )
            for arm in arms
        ],
        lever_names=frozen.lever_names,
        runs_held=sorted(runs.held),
        runs_unfinished=sorted(runs.unfinished),
    )


def _analysis_line(host: EvalHost, held: _HeldAnalysis, campaign: EvalCampaign | None = None) -> AnalysisLine:
    """One analysis's line, over what is kept of it.

    One whose evidence this build cannot read or that does not read back together, or whose document no longer reads,
    is listed as needing regeneration, never allowed to refuse the listing of every other one. A document that no longer
    reads is one the report read renders code-only: its line leads with the one regenerate line. One a retired writer
    wrote (every memo and every plan) leads with that writer's line and counts no findings."""
    head, listed, lead = held.head, held.listed, held.lead
    evidence = listed.evidence
    unreadable = (
        held.refused
        or listed.another_shape(head.id)
        or listed.corrupt
        or (evidence.refused if evidence is not None else None)
    )
    verdict = (
        AnalysisLead(caveats=lead.caveats, verdict=lead.verdict, stopped=lead.stopped).line()
        if lead is not None
        else f"Needs regeneration: {unreadable}"
    )
    needs_regeneration = unreadable
    if (retired := retired_generation(head.basis)) is not None:
        needs_regeneration = f"{retired} ({unreadable})" if unreadable is not None else retired
    elif held.unread is not None:
        why = "; ".join(reason for reason in (held.unread, unreadable) if reason is not None)
        needs_regeneration = f"{NO_LONGER_READS} ({why})"
    return AnalysisLine(
        id=head.id,
        campaign_id=head.campaign_id,
        title=evidence.title if evidence is not None else _campaign_title_of(host, head, campaign),
        basis=head.basis,
        report_plan_id=head.report_plan_id,
        report_doc_id=head.report_doc_id,
        verdict=verdict,
        needs_regeneration=needs_regeneration,
        findings=held.doc.findings if held.doc is not None else 0,
        recommendations=0 if head.recommended_variant_key is None else 1,
        draft=held.doc.draft if held.doc is not None else False,
        generator_model=head.generator_model,
        generated_at=head.generated_at,
        archived=head.archived,
    )


def _campaign_title_of(host: EvalHost, head: AnalysisHead, campaign: EvalCampaign | None) -> str:
    """The title of an analysis whose evidence does not read: its campaign's as it stands, or the campaign's id where
    the campaign is gone. No claim of the evidence: the line says in needs_regeneration that it does not read."""
    stored = campaign if campaign is not None else host.storage.load_campaign(head.campaign_id, head.scope_id)
    return _runs_title(stored, _title_runs(host, stored)) if stored is not None else f"Campaign {head.campaign_id}"


def _deleted_apart(report_doc_id: str) -> str:
    return f"its report document {report_doc_id!r} was deleted apart from it"


def _snapshot_gone(report_doc_id: str, snapshot_id: str) -> str:
    return f"its report document {report_doc_id!r} was written from snapshot {snapshot_id!r}, which is gone"


def _read_report_doc(host: EvalHost, report_doc_id: str, scope_id: str) -> tuple[ListedReportDoc | None, str | None]:
    """What a stored report document says of itself, or why it does not read. Blocking.

    A document that no longer reads (its shape moved, it was deleted apart from its analysis, or the snapshot it was
    written from is gone) says why, never refusing the listing of every other analysis. A headline whose figure keys
    its snapshot no longer resolves is kept as unread, with why: the document's claims still count."""
    try:
        stored = host.storage.load_report_doc(report_doc_id, scope_id)
    except ValidationError as unread:
        # NOSILENT: the line leads with the one regenerate line and counts no claims, so nothing reads it as whole.
        return (
            None,
            f"its report document {report_doc_id!r} does not read under this build ({unread.error_count()} fault(s))",
        )
    if stored is None:
        return None, _deleted_apart(report_doc_id)
    if not host.storage.report_snapshot_stored(stored.snapshot_id, scope_id):
        return None, _snapshot_gone(report_doc_id, stored.snapshot_id)
    headline, headline_unread = None, None
    try:
        headline = stored_headline(host.storage, stored)
    except RefusedInput as unread_headline:
        # NOSILENT: the campaign's line lists code's verdict and says to regenerate (why_regenerate), as the report read
        # lays this document out code-only with the one regenerate line.
        headline_unread = unread_headline.fault
    return (
        ListedReportDoc(
            snapshot_id=stored.snapshot_id,
            findings=len(ReportDoc.model_validate(stored.doc).claims),
            draft=stored.draft,
            headline=headline,
            headline_unread=headline_unread,
        ),
        None,
    )


def analysis_archive(
    host: EvalHost, analysis_id: str, scope_id: str, *, archived: bool, reason: str | None = None
) -> AnalysisLine:
    """Archive or restore a stored analysis — the reversible answer to deleting it.

    Archived, the analysis stays readable and marked, and the insights it minted are retracted from every
    later generation's context for as long as it stays archived; restored, they return
    (:func:`~threetears.evals.run.curation.set_analysis_archived`).

    :param host: The host whose store holds the analysis.
    :param analysis_id: The analysis.
    :param scope_id: The scope it lives in.
    :param archived: ``True`` retires it, ``False`` restores it.
    :param reason: Why it is archived; cleared on restore.
    :return: The analysis as persisted.
    :raises NotFoundError: No analysis with that id in the scope.
    :raises StorageError: The write failed.
    """
    set_analysis_archived(host.storage, analysis_id, scope_id, archived=archived, reason=reason)
    held = _held_analyses(host, host.storage.load_analysis_heads([analysis_id], scope_id), scope_id)
    if not held:
        raise NotFoundError("analysis", analysis_id, remedy=FIND_ANALYSIS)
    return _analysis_line(host, held[0])


def analyses_list(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    cursor: str | None = None,
    limit: int = LIST_PAGE_SIZE,
) -> AnalysisListing:
    """One page of a campaign's stored analyses, newest first, archived ones included, and the next page's cursor.

    :param host: The host whose store is read.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param cursor: The ``next`` of the page before; None reads the first page.
    :param limit: The analyses a page reads, 1 to :data:`~threetears.evals.kernel.list_pages.LIST_PAGE_MAX`.
    :return: The page. No analysis's evidence is read: each line is what was worked out from it once and kept with it
        (:mod:`~threetears.evals.ops.analysis_listed`), so a page costs the same however large its analyses are. An
        analysis stored before that was kept is read whole by the first listing that reaches it, one at a time, and
        keeps it from then on. One found not to read is listed as needing regeneration, with why, and unless its
        version alone says so is read again by every listing that reaches it.
    :raises ValidationFailedError: ``cursor`` is not one ``analyses_list`` returned for this campaign, or ``limit`` is
        out of range.
    """
    filters = {"campaign_id": campaign_id}
    heads, after = host.storage.list_analysis_heads_page(
        scope_id,
        limit=check_page_limit(limit),
        after=None if cursor is None else decode_list_cursor("analyses_list", filters, cursor),
        campaign_id=campaign_id,
    )
    return AnalysisListing(
        campaign_id=campaign_id,
        analyses=[_analysis_line(host, held) for held in _held_analyses(host, heads, scope_id)],
        next=None if after is None else encode_list_cursor("analyses_list", filters, *after),
    )


class UndescribableArmsLine(EvalBaseModel):
    """One stored analysis holding at least one arm whose levels this build cannot describe."""

    analysis_id: str
    campaign_id: str
    archived: bool = Field(description="Whether the analysis is archived.")
    undescribable_arms: int = Field(description="Arms in its variant index carrying levels_unavailable.")
    arms: int = Field(description="Arms in its variant index.")
    reasons: list[str] = Field(description="Each distinct reason its arms give, sorted; an arm may give none.")


class UndescribableArmsListing(EvalBaseModel):
    """The scope's stored analyses that hold an arm whose levels this build cannot describe."""

    scope_id: str
    analyses_read: int = Field(description="Every stored analysis in the scope that was read, archived included.")
    unreadable: list[str] = Field(
        description="The stored analyses found not to read under this build, by id, so nothing is known of their arms; "
        "analyses_list says why of each. One whose arms were counted when it was stored is counted from that, without "
        "reading it again."
    )
    analyses: list[UndescribableArmsLine] = Field(
        description="Those holding at least one undescribable arm, most such arms first."
    )


def analyses_undescribable(host: EvalHost, scope_id: str) -> UndescribableArmsListing:
    """The scope's analyses holding an arm whose levels this build cannot describe, with each one's count and reasons.

    Read off what each analysis keeps of its frozen variant index, which nothing writes again, so the count cannot
    drift from the rows and no evidence is read. The fleet view of the per-arm disclosure, which matters
    most after an ``IDENTITY_VERSION`` bump, when every arm stamped before it may become undescribable at once.
    Every analysis in the scope is read, archived ones and archived campaigns' included, since an archived analysis
    can still be read and restored.

    :param host: The host whose store is read.
    :param scope_id: The scope.
    :return: The listing. The scope's analyses are read :data:`LIST_PAGE_SIZE` at a time, each without its evidence, as
        :func:`analyses_list` reads them.
    """
    lines: list[UndescribableArmsLine] = []
    unreadable: list[str] = []
    read = 0
    after: tuple[Any, str] | None = None
    while True:
        heads, after = host.storage.list_analysis_heads_page(scope_id, limit=LIST_PAGE_SIZE, after=after)
        held = _held_analyses(host, heads, scope_id)
        unreadable += [one.head.id for one in held if one.refused is not None]
        read += sum(one.refused is None for one in held)
        lines += [
            UndescribableArmsLine(
                analysis_id=one.head.id,
                campaign_id=one.head.campaign_id,
                archived=one.head.archived,
                undescribable_arms=one.listed.undescribable_arms,
                arms=one.listed.arms,
                reasons=one.listed.undescribable_reasons,
            )
            for one in held
            if one.listed.undescribable_arms
        ]
        if after is None:
            break
    lines.sort(key=lambda line: (-line.undescribable_arms, line.campaign_id, line.analysis_id))
    return UndescribableArmsListing(
        scope_id=scope_id, analyses_read=read, unreadable=sorted(unreadable), analyses=lines
    )


def _generation_settings(host: OpsHost) -> AnalysisGeneration:
    """The host's generation settings, or a refusal saying it generates none here."""
    if host.generation is None:
        raise ValidationFailedError(
            "this host does not generate analyses here: it was mounted without generation settings "
            "(OpsHost.generation), so a generation has no report budget or time limit to run under",
            remedy=(
                "read the campaign's code-only report with report_read; a generation needs the host's operator to "
                "mount it with OpsHost.generation"
            ),
        )
    return host.generation


#: Where a host that generates analyses sets the report's budget, as the refusal of a host with none names it.
_REPORT_BUDGET_REMEDY = (
    "the host's operator sets AnalysisGeneration.report_budget (a callable returning the host's ReportBudget for one "
    "report, read from the host's configuration as each generation starts) on the OpsHost its actions are mounted with"
)

#: What a report writer's estimate does not check, as it says so: its answer reads no run.
_EVIDENCE_UNCHECKED: Final = (
    "the campaign's evidence: it is checked when the job freezes it, and a campaign whose runs resolve none, or "
    "cannot be read, ends the job refused before any turn"
)

#: What the host's ``analyst`` client forwards, beside ``model_name``, for the report writer to run on it.
_TURN_MODEL_MEMBERS: Final = ("turn_session", "turn_pricing_refusal")


class ReportWriter(Protocol):
    """What ``analysis_generate``'s job writes the report with: the action layer's writer, bound to its caller.

    :func:`~threetears.evals.actions.report_writing.campaign_report_writer` is the one a host's actions hand it:
    ``write_report`` on the campaign, which it freezes first, every tool call of both sessions run as the caller who
    started the generation, and the stored document naming them. The job calls it with the host and these keywords:
    ``model`` (the ``analyst`` client, as a turn model), ``budget`` (the report's budget), ``campaign_id``, ``limits``
    (the host's ``AnalysisGeneration.limits``, unchanged) and ``tally`` (which the job reads however the writing
    ends); it returns what ``write_report`` returns, and raises what it raises (``ReportNotStored`` when the store
    refused the document).

    Its call is declared opaque on purpose: a host never builds one or reads what it returns (the action hands the
    job its own), so none of the report writer's types is part of the surface ``analysis_generate`` names.
    """

    def __call__(self, host: OpsHost, **arguments: Any) -> Awaitable[Any]:  # Any: the writer's keywords and result
        """Write the campaign's report (the class docstring says with what)."""
        ...


class ReportWriterCall(Protocol):
    """:class:`ReportWriter`'s call, typed: as the job makes it and as the action's writer is checked against it, so a
    keyword renamed on either side is caught by the type checker."""

    async def __call__(
        self,
        host: OpsHost,
        *,
        model: TurnModel,
        budget: ReportBudget,
        campaign_id: str,
        limits: WriterLimits,
        tally: Tally,
    ) -> ReportWritten: ...


def _report_budget_of(generation: AnalysisGeneration) -> Callable[[], ReportBudget]:
    """The host's report budget, or a refusal saying where to set it."""
    if generation.report_budget is None:
        raise ValidationFailedError(
            "this host has set no budget for a report, so a generation has nothing to admit its turns against; "
            "nothing was frozen or sent",
            remedy=_REPORT_BUDGET_REMEDY,
        )
    return generation.report_budget


def _turn_model(client: BoundCompletionClient) -> TurnModel:
    """The host's ``analyst`` client as the turn model the report writer runs on, or a refusal naming what it lacks."""
    if missing := [name for name in _TURN_MODEL_MEMBERS if not callable(getattr(client, name, None))]:
        raise ValidationFailedError(
            f"the host's client for the analyst role ({type(client).__name__}, model {client.model_name!r}) is not a "
            f"turn model: it has no {' and no '.join(missing)}, so the report writer cannot run on it; nothing was "
            "frozen, sent or spent",
            remedy=(
                "return a turn model for the analyst role (providers.Model is one); a wrapper around one forwards its "
                "'turn_session' and 'turn_pricing_refusal' methods, and wraps the session client 'turn_session' returns"
            ),
        )
    return cast("TurnModel", client)


async def _analyst_client(host: EvalHost, model: str | None) -> BoundCompletionClient:
    """The host's ``analyst`` client, its default writer held to the host's allowed writers.

    :raises ValidationFailedError: The host supplies no clients, or its default writer is not one it allows (the client
        released).
    """
    try:
        clients = host.completion_clients("an analysis generation")
    except RefusedInput as refused:
        raise ValidationFailedError(refused.fault, remedy=refused.remedy) from refused
    client = clients("analyst", model)
    if model is None and (ineligible := host.profile.analysis_writer_refusal(client.model_name)) is not None:
        await _release(client)
        raise ValidationFailedError(f"the host's default writer: {ineligible}", remedy=WRITER_REMEDY)
    return client


async def _release(client: BoundCompletionClient) -> None:
    """Release a client the generation built and will not run on, as every role's client is released."""
    async with client:
        pass


async def _pricing_refusal(model: TurnModel) -> str | None:
    """Why the report's turns cannot be bounded on ``model``, as a sentence; ``None`` when every one can be."""
    try:
        unpriced = await model.turn_pricing_refusal()
    except ValueError as unsendable:
        return f"the model sends no turn ({unsendable})"
    return None if unpriced is None else f"its turns cannot be bounded before they are sent: {unpriced}"


def _skill_digest() -> str:
    """The analyst skill's digest: a report generation's provenance. Blocking (it reads the skill's files)."""
    return load_skill().digest


async def analysis_estimate(
    host: OpsHost, campaign_id: str, scope_id: str, *, model: str | None = None
) -> AnalysisGenerationEstimate:
    """What a campaign's generation would be held to before it starts: the report's budget as its bound, making no call.

    The start's own checks, in its call: the host generates analyses here, has set a report budget, the campaign
    exists, a writer the call names is one the host allows, and the host's ``analyst`` client is a turn model whose
    turns can be bounded before they are sent; ``would_start`` is their answer. It reads no run, so the campaign's
    evidence is not checked here but when the job freezes it, and the estimate says so (``unchecked``). The bound is the budget's cap, which
    every turn is admitted against, and ``max_calls`` the most turns the writer can send under the host's
    ``AnalysisGeneration.limits`` (:func:`~threetears.evals.kernel.inner_ceilings.writer_turns`), or the report
    budget's turn cap where that is fewer. No turn is priced here: a turn's price
    depends on the conversation before it.

    :param host: The host: its generation settings and its clients.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param model: The writer model, or ``None`` for the host's default.
    :return: The estimate.
    :raises ValidationFailedError: The host generates no analyses here, has set no report budget, supplies no clients,
        or the writer model is not one the host allows.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    generation = _generation_settings(host)
    budget = _report_budget_of(generation)()
    eval_host = host.eval_host
    await run_blocking(eval_host.blocking_executor, _refuse_unstartable, eval_host, campaign_id, scope_id, model)
    client = await _analyst_client(eval_host, model)
    try:
        refusal: str | None = None
        try:
            turn_model = _turn_model(client)
            # Priced only under a dollar budget, as the start prices it: a token and turn budget asks for no price.
            refusal = await _pricing_refusal(turn_model) if budget.usd is not None else None
        except ValidationFailedError as refused:
            refusal = str(refused)
        return AnalysisGenerationEstimate(
            campaign_id=campaign_id,
            generator_model=client.model_name,
            first_call_ceiling_usd=None,
            max_calls=min(writer_turns(generation.limits), budget.turns or writer_turns(generation.limits)),
            cap_usd=budget.usd,
            would_start=refusal is None,
            refusal=refusal,
            bound=f"{_budget_words(budget)}, which admits every turn before it is sent",
            unchecked=_EVIDENCE_UNCHECKED,
        )
    finally:
        await _release(client)


class _Prepared(NamedTuple):
    """What a generation's preparation built and checked: the ``analyst`` client, as a turn model, the budget and the
    loop's limits."""

    client: BoundCompletionClient
    model: TurnModel
    budget: ReportBudget
    limits: WriterLimits


async def analysis_generate(
    host: OpsHost, campaign_id: str, scope_id: str, *, writer: ReportWriter, model: str | None = None
) -> JobsStarted:
    """Start a campaign's generation as a job, after the checks that cost a read or two; the job writes its report.

    The call checks only what is cheap — the host generates analyses here and has set a report budget, the campaign
    exists, no generation of it is running, and a writer the call names is one the host allows — then records the
    attempt ``running``, carrying its lease, and returns its job. The job prepares: it builds the host's ``analyst``
    client, holds the host's default writer to its allowed list, refuses a client that is not a turn model (naming the
    two methods a wrapper forwards) and one whose turns cannot be bounded before they are sent. A refusal there ends the
    attempt ``failed`` with ``refused before any call: <why>`` and the refusal's kind (``job_poll`` reads it), releases
    the client, and freezes, sends and spends nothing.

    **The report writer writes the analysis.** The job runs ``writer`` (``write_report`` on the campaign, which freezes
    its evidence first) on the ``analyst`` client, both the analyst and the report editor, every turn admitted against
    the host's report budget (``AnalysisGeneration.report_budget``, the only admission: a caller cannot raise it), the
    whole held to ``AnalysisGeneration.limits`` (passed unchanged) and bounded by ``AnalysisGeneration.budget_s``. On an ending that stores a document (``stored``,
    ``stored_with_findings``, ``over_budget`` with a reviewed draft), the job mints an analysis linking it
    (``basis`` ``doc``, ``report_doc_id``), its recommended variant when the document recommends exactly one arm, and
    an insight per durable claim, and records the attempt ``stored``. An ending that stores nothing (``refused``,
    ``review_failed``, ``failed``, or a store that refused the document) ends the attempt ``refused`` or ``failed``
    with the ending and its reason. Either way the attempt keeps what the turns came to (turns as calls, the unpriced
    ones counted apart, the priced cost a floor beside them), and the report's spend is ledgered once, in one row under
    purpose ``analysis``, when the writing ends, so :func:`~threetears.evals.ops.scope_out_of_run_spend` reads it: its
    cost is ``None`` (unpriced) when any turn was unpriced, never $0. The host's out-of-run cap is not read: the
    report budget is the only admission. The attempt's and the analysis's provenance is the analyst skill's digest.

    :param host: The host: its generation settings, its clients and the job manager the task runs under.
    :param campaign_id: The campaign to analyse.
    :param scope_id: The scope it lives in.
    :param writer: What writes the report, bound to the caller who started it (the action's
        :func:`~threetears.evals.actions.report_writing.campaign_report_writer`).
    :param model: The writer model, or ``None`` for the host's default.
    :return: The generation's one job. Poll it: a refusal its preparation met ends the job refused rather than raising
        here.
    :raises ValidationFailedError: The host generates no analyses here, has set no report budget, or the named writer
        model is not one the host allows (``HostProfile.analysis_writer_models``).
    :raises ConflictError: A generation of this campaign is already running — in this process, or in any process:
        the campaign's generation slot names an attempt whose lease is live. The refusal names that attempt's
        job.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    generation = _generation_settings(host)
    report_budget = _report_budget_of(generation)
    manager = host.launch.job_manager
    key = generation_key(campaign_id, scope_id)
    eval_host = host.eval_host
    executor = eval_host.blocking_executor
    held = manager.active_task_ids(key)
    if held and not await run_blocking(executor, _live_attempt, eval_host, held[0], scope_id):
        # The task still holding the key in this process has already written its attempt's ending, so job_poll says
        # it is done: it is unwinding (releasing its client and its slot). Wait for that rather than refusing a start
        # its caller was just told it may make; a task that does not finish unwinding is refused as running.
        try:
            await asyncio.wait_for(manager.wait_for(held), timeout=ENDED_TASK_UNWIND_S)
        except TimeoutError:
            # NOSILENT: a task still unwinding after the wait keeps the key, and is refused as running below
            pass
        held = manager.active_task_ids(key)
    holder = held[0] if held else await run_blocking(executor, _live_slot_holder, eval_host, campaign_id, scope_id)
    if holder is not None:
        raise _already_running(campaign_id, holder)
    campaign = await run_blocking(executor, _refuse_unstartable, eval_host, campaign_id, scope_id, model)
    skill_digest = await run_blocking(executor, _skill_digest)

    started = running_analysis_attempt(
        attempt_id=str(uuid.uuid7()),
        campaign_id=campaign_id,
        scope_id=scope_id,
        model=model,
        prompt_id=skill_digest,
    )
    attempt_id = started.id
    # What the attempt reads as it ends without a call: the running record, and once the job has built the client, the
    # writer it resolved.
    current = started
    leases = host.launch.job_leases

    def save_started() -> None:
        # Written carrying its lease before the job starts, so its first poll — in any process — finds it running.
        started.lease = leases.grant()
        eval_host.storage.save_analysis_attempt(started)

    await run_blocking(executor, save_started)

    async def end_unrun(why: str, *, outcome: AttemptOutcome = "failed", refused_by: Exception | None = None) -> None:
        # The generation goes no further and made no call: end the attempt it recorded, so none is left reading
        # `running` that nothing runs. Every path that stops between the attempt's first write and its first turn comes
        # here — in the call (the slot lost, the job not started) and in the job (its preparation refused or
        # cancelled). A failed ending write is logged, not raised: the caller raises the reason it stopped.
        ended = current.model_copy(
            update={
                "outcome": outcome,
                "error": f"refused before any call: {why}" if outcome == "failed" else why,
                "created_at": utc_now_iso(),
                "refusal": job_refusal(refused_by) if isinstance(refused_by, EvalServiceError) else None,
            }
        )
        try:
            await run_blocking(executor, write_held_record, eval_host.storage, ANALYSIS_JOB, ended, leases=leases)
        except JobFenced:
            # NOSILENT: the attempt already reads ended (written lost elsewhere), which is the answer every poll reads
            log.warning(
                "eval.generate_analysis campaign=%s scope=%s attempt %s stopped before any call (%s); it had already "
                "ended",
                campaign_id,
                scope_id,
                attempt_id,
                why,
            )
        # prawduct:ok-broad-except — the reason the generation stopped is what its caller is told; this is logged beside it
        except Exception as unwritten:
            # NOSILENT: every caller of end_unrun raises the reason the generation stopped right after it, and the
            # attempt, which made no call, reads lost once its lease lapses rather than running.
            contain(
                unwritten,
                log=log,
                what=(
                    f"eval.generate_analysis campaign={campaign_id} scope={scope_id} attempt {attempt_id} stopped "
                    f"before any call ({why}), and its ending could not be written; it reads lost once its lease "
                    "lapses"
                ),
                level="error",
            )

    # The one step that decides between processes: a conditional write of the campaign's generation slot. The
    # attempt is recorded first, so a start that loses this race finds the winner's attempt to name.
    try:
        holder = await run_blocking(executor, _claim_generation_slot, eval_host, campaign_id, scope_id, attempt_id)
    except BaseException as broke:
        await end_unrun(
            "its start was cancelled"
            if isinstance(broke, asyncio.CancelledError)
            else f"the campaign's generation slot could not be claimed: {broke}"
        )
        raise
    if holder is not None:
        refusal = _already_running(campaign_id, holder)
        await end_unrun(str(refusal), refused_by=refusal)
        raise refusal

    async def resolved(writer_model: str) -> None:
        # The writer the client resolved goes on the running attempt before anything is frozen, so a refusal after it
        # leaves an attempt naming its writer. The ending writes it again, so a write that fails here loses nothing.
        nonlocal current
        current = started.model_copy(update={"generator_model": writer_model, "created_at": utc_now_iso()})
        try:
            await run_blocking(executor, write_held_record, eval_host.storage, ANALYSIS_JOB, current, leases=leases)
        except StorageError, ConflictError:
            # NOSILENT: the ending rewrites it; until then the running attempt reads as it was started
            log.warning(
                "eval.generate_analysis attempt %s campaign=%s: its resolved writer could not be recorded before its "
                "first turn; the ending records it",
                attempt_id,
                campaign_id,
            )

    async def built() -> _Prepared:
        # The client, the host's default writer, the turn model and its pricing. Whatever stops it, the client it
        # built is released before the stop goes on: nothing will run on it.
        client = await _analyst_client(eval_host, model)
        try:
            turn_model = _turn_model(client)
            await resolved(client.model_name)
            budget = report_budget()
            # A dollar budget admits each turn on its price, so a model whose turns cannot be priced is refused here; a
            # token and turn budget asks for no price.
            if budget.usd is not None and (unpriced := await _pricing_refusal(turn_model)) is not None:
                raise ValidationFailedError(
                    f"the report was not started, and nothing was frozen, sent or spent: {unpriced}",
                    remedy=(
                        "hand the analyst role a model whose turns the client can price (load its price catalogue, "
                        "give the model a pricer, or name a model it prices)"
                    ),
                )
            return _Prepared(client=client, model=turn_model, budget=budget, limits=generation.limits)
        except BaseException:
            await _release(client)
            raise

    async def prepare() -> _Prepared | None:
        # Every refusal ends the attempt with nothing frozen or sent. A refusal is a designed ending, not a task
        # failure: the attempt records it and this returns None, so the manager logs no error for it. What nobody
        # designed for (a store that raised) is recorded the same way and raised on as itself.
        try:
            async with manager.job_timeout_factory(generation.preparation_budget_s):
                return await built()
        except JobFenced:
            raise
        except asyncio.CancelledError:
            await end_unrun("cancelled before any call, while the generation was being prepared", outcome="cancelled")
            raise
        except EvalJobTimeout as timed_out:
            await end_unrun(f"preparation did not finish in {PageForms.off_page().lone(timed_out.budget_s).text} s")
            return None
        except EvalServiceError as refused:
            await end_unrun(str(refused), refused_by=refused)
            return None
        # prawduct:ok-broad-except — recorded on the attempt, then raised on as itself
        except Exception as broke:
            await end_unrun(f"the generation could not be prepared ({type(broke).__name__}: {broke})")
            raise

    async def work() -> None:
        try:
            prepared = await prepare()
            if prepared is None:
                return
            await _write_doc_analysis(
                host,
                prepared,
                WrittenAttempt(
                    attempt_id=attempt_id,
                    campaign_id=campaign_id,
                    scope_id=scope_id,
                    generator_model=prepared.client.model_name,
                    prompt_id=skill_digest,
                    started_at=started.started_at,
                    leases=leases,
                ),
                campaign=campaign,
                writer=writer,
                deadline=manager.job_timeout_factory(generation.budget_s),
            )
        except JobFenced as fenced:
            # NOSILENT: the attempt's record, written lost elsewhere, is the answer every poll reads; nothing here
            # wrote after it.
            log.warning("eval.generate_analysis campaign=%s scope=%s stopped: %s", campaign_id, scope_id, fenced)

    try:
        # The writing enters its own budget (``deadline``), so its attempt can say it timed out: one entered around the
        # task would reach the writing as a cancel.
        manager.start_task(attempt_id, work, budget_s=None, key=key, record=(ANALYSIS_JOB, scope_id))
    except ConflictError as lost_race:
        # Another start in this process took the key while this one recorded its attempt.
        await end_unrun(str(lost_race), refused_by=lost_race)
        raise
    return JobsStarted(
        jobs=[
            JobHandle(
                job_id=analysis_job_id(campaign_id, attempt_id),
                kind="analysis",
                target_id=campaign_id,
                label=started.generator_model,
            )
        ]
    )


def _attempt_tally(tally: Tally, *, skill_digest: str, refusals: Sequence[str] = ()) -> GenerationTally:
    """What the attempt keeps of the turns sent: each turn sent a call, its reply back or not; each reply that
    reported no cost an unpriced call (a turn whose reply never came adds nothing and is not one); the priced turns'
    cost (a floor whenever a reply is unpriced); and the model each reply named."""
    turns = tally.turns
    return GenerationTally(
        calls=tally.sent,
        returned=len(turns),
        unreported_cost=sum(1 for turn in turns if turn.cost_usd is None),
        token_cost=math.fsum(turn.cost_usd for turn in turns if turn.cost_usd is not None),
        reported_models=[turn.served_model or turn.model for turn in turns],
        refusals=list(refusals),
        prompt_version=skill_digest,
    )


def _summed(counts: Sequence[int | None]) -> int | None:
    """The sum, or ``None`` when any count is unknown."""
    return None if any(count is None for count in counts) else sum(count or 0 for count in counts)


def _budget_words(budget: ReportBudget) -> str:
    """The report's budget in words, as its ledger row and its estimate say what admitted the turns."""
    if budget.usd is not None:
        return f"the report budget of {budget.spelled}"
    # A token and turn budget names no dollars: it is never read as a $0 cap.
    return f"the {budget.spelled} report budget, with no dollar cap"


def _spend_row(
    tally: Tally, attempt: WrittenAttempt, campaign: EvalCampaign, budget: ReportBudget
) -> OutOfRunSpend | None:
    """The report's one out-of-run ledger row, ``None`` for a report that sent no turn.

    It states every turn sent (``calls``, a turn whose reply never came included), the priced share, the replies
    nothing priced and the turns whose reply never came apart (``priced_usd``, ``unpriced_calls``, ``raised_calls``)
    and what admitted them (``admitted_by``, the report budget). Its total, ``cost_usd``, is ``None`` whenever a reply
    is unpriced (``Tally.spent_usd``): never $0, and never the priced share read as the whole. A turn whose reply never
    came is no unpriced spend: it reported no usage and adds nothing to the total or the tokens, as the eval result's
    usage counts it unanswered (owner, 2026-10-27), so a report the provider failed one turn of is priced at the turns
    that came back.
    """
    if not tally.sent:
        return None
    turns = tally.turns
    priced, unpriced = tally.priced_usd(), tally.unpriced_turns()
    served = {turn.served_model for turn in turns}
    sources = sorted({turn.price_source for turn in turns if turn.price_source is not None})
    return OutOfRunSpend(
        scope_id=attempt.scope_id,
        purpose="analysis",
        model=attempt.generator_model,
        served_model=served.pop() if len(served) == 1 else None,
        outcome="completed",
        prompt_tokens=_summed([turn.input_tokens for turn in turns]),
        completion_tokens=_summed([turn.output_tokens for turn in turns]),
        reasoning_tokens=_summed([turn.reasoning_tokens for turn in turns]),
        # The total is the priced share itself when every turn is priced: one figure, never two sums of it.
        cost_usd=None if unpriced else priced,
        price_source=", ".join(sources) if sources else None,
        subject_id=campaign.subject_id,
        campaign_id=attempt.campaign_id,
        calls=tally.sent,
        unpriced_calls=unpriced,
        raised_calls=tally.unreturned_turns(),
        priced_usd=priced,
        admitted_by=_budget_words(budget),
    )


async def _ledgered(
    host: EvalHost, tally: Tally, attempt: WrittenAttempt, campaign: EvalCampaign, budget: ReportBudget
) -> None:
    """Ledger a report's spend under purpose ``analysis``, once its writing has ended; a failed write is logged."""
    row = _spend_row(tally, attempt, campaign, budget)
    if row is None:
        return

    def write() -> None:
        host.storage.save_out_of_run_spend(row)

    try:
        await run_blocking(host.blocking_executor, write)
    except StorageError:
        # NOSILENT: the attempt's ending, written next, keeps what the turns cost; the ledger misses this report.
        log.exception(
            "eval.generate_analysis attempt %s campaign=%s: its %d turn(s) could not be ledgered; the attempt keeps "
            "what they cost",
            attempt.attempt_id,
            attempt.campaign_id,
            tally.sent,
        )


async def _write_doc_analysis(
    host: OpsHost,
    prepared: _Prepared,
    attempt: WrittenAttempt,
    *,
    campaign: EvalCampaign,
    writer: ReportWriter,
    deadline: AbstractAsyncContextManager[Any],
) -> None:
    """Write the campaign's report on the prepared client within ``deadline``, then store its analysis and its ending.

    The account is :func:`analysis_generate`'s. Every ending is recorded on the attempt with the tally's counts; a
    stored document mints its analysis and insights (:func:`~threetears.evals.analysis.doc_analysis.doc_analysis`),
    committed by :func:`~threetears.evals.analysis.service.record_written_generation`.

    :raises EvalJobTimeout: ``deadline`` ran out; the attempt reads ``timed_out``.
    :raises JobFenced: The attempt was written lost before its ending.
    """
    eval_host = host.eval_host
    tally = Tally()
    written: ReportWritten | None = None
    not_stored: ReportNotStored | None = None

    ledgered = False

    async def ledger() -> None:
        # Once per report, whichever ending writes it.
        nonlocal ledgered
        if not ledgered:
            ledgered = True
            await _ledgered(eval_host, tally, attempt, campaign, prepared.budget)

    async def ended(
        outcome: AttemptOutcome, error: str, *, refused_by: EvalServiceError | None = None, refusals: Sequence[str] = ()
    ) -> None:
        # The ending is written whatever the ledger's write does: a report is never left with no ending.
        try:
            await ledger()
        finally:
            await record_written_generation(
                eval_host,
                attempt,
                outcome=outcome,
                tally=_attempt_tally(tally, skill_digest=attempt.prompt_id, refusals=refusals),
                bundle_fingerprint="",
                error=error,
                refused_by=refused_by,
            )

    try:
        async with prepared.client, deadline:
            try:
                # The public protocol is opaque (its docstring says why); the job calls it as :class:`ReportWriterCall`.
                written = await cast("ReportWriterCall", writer)(
                    host,
                    model=prepared.model,
                    budget=prepared.budget,
                    campaign_id=attempt.campaign_id,
                    limits=prepared.limits,
                    tally=tally,
                )
            except ReportNotStored as refused:
                not_stored, written = refused, refused.written
    except EvalJobTimeout as timed_out:
        # Its own budget ran out mid-flight: not someone deciding to stop it, so not `cancelled`.
        await ended("timed_out", timed_out_detail(timed_out))
        raise
    except asyncio.CancelledError:
        await ended(
            "cancelled",
            f"cancelled mid-flight by the caller's budget or disconnect, or a shutdown, after {tally.sent} turn(s)",
        )
        raise
    except (EvalServiceError, ValueError) as refused:
        if tally.sent:
            # Raised after turns were sent: no refusal of the start, and never recorded as one. Kept by its kind.
            await ended("failed", f"the report writer failed after {tally.sent} turn(s) ({type(refused).__name__})")
            raise
        # Refused before any turn: the freeze (the campaign resolves no runs), or the writer's own check of the model
        # (one it cannot bound, or one that sends no turn).
        unsent = (
            refused
            if isinstance(refused, EvalServiceError)
            else ValidationFailedError(str(refused), remedy="start the generation again")
        )
        await ended("failed", f"refused before any call: the report was not written: {refused}", refused_by=unsent)
        return
    # prawduct:ok-broad-except — recorded on the attempt by its kind alone (a provider's text may hold the account), then raised on as itself
    except Exception as broke:
        await ended("failed", f"the report writer failed after {tally.sent} turn(s) ({type(broke).__name__})")
        raise
    outcome = written.outcome
    if written.gaps_not_stored is not None:
        await _note_gaps_not_stored(eval_host, attempt, written)
    if not_stored is not None or written.stored is None:
        reason = (
            f"{not_stored}; any session it wrote before the store failed is under report document "
            f"{not_stored.report_doc_id}, which delete_report_doc removes"
            if not_stored is not None
            else outcome.reason or "it stored nothing"
        )
        why: EvalServiceError | None
        if outcome.defect is not None:
            # The package's own failure, not the client's: no refusal of the work and never the provider's, so the job
            # carries no refusal kind, and its error names the type, where it was raised and the last tool call, which
            # the loop's log record carries with the traceback.
            error = f"the report writer ended {written.ending} on {outcome.defect.line()}"
            why = None
        elif outcome.failure is not None:
            # The client's failure: its text may hold a provider's account, so the record keeps what the host's
            # describer says is safe, as a planned generation's does, and a withheld payload is the provider's refusal.
            failure = describe_failure(
                eval_host.failure_describer, outcome.failure, logger=log, where="eval.generate_analysis"
            )
            error = f"the report writer ended {written.ending}: {failure.description}"
            why = (
                ValidationFailedError(error, remedy="start the generation again")
                if traceback_is_safe(failure)
                else ProviderRefusedError(f"analysis generation failed: {failure.description}")
            )
        else:
            error = f"the report writer ended {written.ending}: {reason}"
            why = ValidationFailedError(
                error, remedy="start the generation again; the attempt keeps what its turns cost"
            )
        if written.sessions_attempt_id is not None:
            error += (
                f"; its sessions are stored under {written.sessions_attempt_id} "
                f"(load_report_sessions, delete_report_doc removes them)"
                if written.sessions_not_stored is None
                else f"; its sessions were not stored ({written.sessions_not_stored})"
            )
        await ended(
            "refused" if outcome.ending == "refused" else "failed",
            error,
            refused_by=why,
            refusals=[fault.line() for fault in outcome.faults],
        )
        return
    stored = written.stored
    # Everything between the stored document and its attempt's ending: a failure here is recorded as the ending, so a
    # stored document is never left with no attempt saying what became of it. From record_written_generation on, the
    # ending is its own to write.
    try:
        minted = await _minted_doc_analysis(host, stored, written.snapshot_id, attempt, tally)
        await ledger()
    except asyncio.CancelledError:
        await ended(
            "cancelled",
            f"cancelled after report document {stored.id} was stored, before its analysis was; {_unlinked(stored.id)}",
        )
        raise
    # prawduct:ok-broad-except — a stored document's analysis failing is a defect, never the writer's: recorded as the ending, then raised on as itself
    except Exception as unminted:
        await ended(
            "failed",
            f"the report document {stored.id} is stored, and its analysis could not be built or ledgered "
            f"({type(unminted).__name__}: {unminted}); {_unlinked(stored.id)}",
        )
        raise
    insights = await record_written_generation(
        eval_host,
        attempt,
        outcome="stored",
        tally=_attempt_tally(tally, skill_digest=attempt.prompt_id),
        bundle_fingerprint=minted.analysis.generation.bundle_fingerprint,
        stored=(minted.analysis, minted.insights),
    )
    await _keep_written(eval_host, minted.analysis)
    log.info(
        "eval.generate_analysis stored campaign=%s analysis=%s report_doc=%s ending=%s insights=%d turns=%d model=%s",
        attempt.campaign_id,
        minted.analysis.id,
        stored.id,
        written.ending,
        len(insights),
        tally.sent,
        attempt.generator_model,
    )


async def _minted_doc_analysis(
    host: OpsHost, stored: EvalReportDoc, snapshot_id: str, attempt: WrittenAttempt, tally: Tally
) -> DocAnalysis:
    """The analysis linking ``stored`` and its insights, minted over its snapshot's bundle: the one mint both a
    generation's job (:func:`_write_doc_analysis`) and a report written outside one (:func:`link_written_report`) make.

    :raises StorageError: The snapshot is gone, or holds no bundle.
    """
    eval_host = host.eval_host
    snapshot = await run_blocking(
        eval_host.blocking_executor, eval_host.storage.load_report_snapshot, snapshot_id, attempt.scope_id
    )
    if snapshot is None or snapshot.bundle is None or snapshot.bundle_assembled_at is None:
        raise StorageError(f"the report document {stored.id} is stored, and its snapshot {snapshot_id} holds no bundle")
    return doc_analysis(
        CampaignBundle.from_dict(snapshot.bundle, what=f"report snapshot {snapshot.id}"),
        await snapshot_input(host, attempt.scope_id, snapshot_id),
        stored,
        input_digest=snapshot.report_input_digest,
        writer_model=attempt.generator_model,
        skill_digest=attempt.prompt_id,
        bundle_assembled_at=snapshot.bundle_assembled_at,
        token_cost=tally.spent_usd(),
        bounces=tally.to_json()["total"]["bounce_kinds"],
    )


async def link_written_report(
    host: OpsHost,
    written: ReportWritten,
    *,
    campaign_id: str,
    scope_id: str,
    writer_model: str,
    started_at: str,
    tally: Tally,
) -> EvalAnalysis:
    """Link a report written outside a generation's job (the harness door's ``analyse``) as its campaign's analysis.

    What :func:`analysis_generate`'s job does once its writer stores a document, with no job around it: the same
    analysis is minted (``basis`` ``doc``, ``report_doc_id``) with its insights, and committed by
    :func:`~threetears.evals.analysis.service.record_written_generation` under an attempt of its own, recorded
    ``stored`` with what the turns came to, so ``report`` and ``report_read`` serve the document's page and the
    campaign's analysis fields follow the rules every analysis follows. Its provenance is the analyst skill's digest.
    No generation slot is claimed and nothing is ledgered: the caller ran the writing and holds its spend.

    :param host: The host whose store holds the campaign, the document and its snapshot.
    :param written: The writing, which stored a document.
    :param campaign_id: The campaign the document is about.
    :param scope_id: The scope it lives in.
    :param writer_model: The model the report was written with.
    :param started_at: When the writing started (ISO-8601).
    :param tally: The tally every turn of the writing was counted in.
    :return: The analysis stored.
    :raises ValueError: The writing stored no document.
    :raises StorageError: The snapshot holds no bundle, or the analysis or an insight could not be stored.
    """
    stored = written.stored
    if stored is None:
        raise ValueError(f"the writing ended {written.ending} and stored no document, so there is nothing to link")
    eval_host = host.eval_host
    attempt = WrittenAttempt(
        attempt_id=str(uuid.uuid7()),
        campaign_id=campaign_id,
        scope_id=scope_id,
        generator_model=writer_model,
        prompt_id=await run_blocking(eval_host.blocking_executor, _skill_digest),
        started_at=started_at,
        leases=None,
    )
    minted = await _minted_doc_analysis(host, stored, written.snapshot_id, attempt, tally)
    await record_written_generation(
        eval_host,
        attempt,
        outcome="stored",
        tally=_attempt_tally(tally, skill_digest=attempt.prompt_id),
        bundle_fingerprint=minted.analysis.generation.bundle_fingerprint,
        stored=(minted.analysis, minted.insights),
    )
    await _keep_written(eval_host, minted.analysis)
    return minted.analysis


async def _keep_written(host: EvalHost, analysis: EvalAnalysis) -> None:
    """Keep what a listing says of an analysis just stored (:func:`_keep_listed`), so no listing reads its evidence.

    The analysis is stored and its ending recorded, so a failure here changes neither: it is recorded, and the first
    listing that reaches the analysis works the words out instead."""
    with contained(f"eval.analysis_listed analysis={analysis.id}: not kept when it was generated", log=log):
        await run_blocking(host.blocking_executor, _keep_listed, host, analysis)


async def _note_gaps_not_stored(host: EvalHost, attempt: WrittenAttempt, written: ReportWritten) -> None:
    """Note on the attempt that its report write's gaps were not stored, so ``job_poll`` shows it beside the ending.

    The write recorded the failure on its logger and carried it on its result (``ReportWritten.gaps_not_stored``); a
    note the store also refuses is recorded here at error level, and the job goes on to its ending either way.
    """
    entry = (
        f"report writer: {len(written.gaps)} gaps and notices were not stored ({written.gaps_not_stored}); the "
        "generation's ending is unaffected"
    )
    try:
        await run_blocking(
            host.blocking_executor,
            note_job_fault,
            host.storage,
            ANALYSIS_JOB,
            attempt.attempt_id,
            attempt.scope_id,
            entry,
        )
    except (ConflictError, StorageError) as unnoted:
        contain(unnoted, log=log, what=f"eval.generate_analysis attempt {attempt.attempt_id}: {entry}", level="error")


def _unlinked(report_doc_id: str) -> str:
    """What an attempt's ending says of a stored report document no analysis links: what removes it."""
    return f"no analysis links report document {report_doc_id}, which delete_report_doc removes"


def _refuse_unstartable(host: EvalHost, campaign_id: str, scope_id: str, model: str | None) -> EvalCampaign:
    """Refuse a start whose campaign does not resolve, or that names a writer the host does not allow — one read.

    The checks a start makes in its call. Everything that reads the campaign's runs is its job's.

    :return: The campaign.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises ValidationFailedError: ``model`` is not one the host allows.
    """
    campaign = host.storage.load_campaign(campaign_id, scope_id)
    if campaign is None:
        raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
    if model is not None and (ineligible := host.profile.analysis_writer_refusal(model)) is not None:
        raise ValidationFailedError(ineligible, remedy=WRITER_REMEDY)
    return campaign


def _already_running(campaign_id: str, attempt_id: str) -> ConflictError:
    """The refusal of a second generation of a campaign, naming the live one's job."""
    return ConflictError(
        f"a generation of campaign '{campaign_id}' is already running (job {analysis_job_id(campaign_id, attempt_id)})",
        remedy="poll it with job_poll rather than starting another",
    )


def _live_attempt(host: EvalHost, attempt_id: str, scope_id: str) -> bool:
    """Whether an attempt still runs in some process: read as every process reads it, settled first."""
    attempt, _ = settle_job_record(host.storage, ANALYSIS_JOB, attempt_id, scope_id)
    return attempt is not None and not ANALYSIS_JOB.ended(attempt)


def _live_slot_holder(host: EvalHost, campaign_id: str, scope_id: str) -> str | None:
    """The attempt holding the campaign's generation slot while it still runs; ``None`` when the slot is free.

    A read before anything is prepared or spent, so a start that would lose is refused at once; the claim
    (:func:`_claim_generation_slot`) is what decides.
    """
    slot, _ = host.storage.load_generation_slot_with_etag(campaign_id, scope_id)
    if slot is None or not _live_attempt(host, slot.attempt_id, scope_id):
        return None
    return slot.attempt_id


def _claim_generation_slot(host: EvalHost, campaign_id: str, scope_id: str, attempt_id: str) -> str | None:
    """Claim the campaign's generation slot for ``attempt_id`` — atomically, against every process.

    The slot is created with a create-only write when the campaign has none, and taken over with ``if_match`` from
    an attempt that has ended (its lease lapsed counts: it is settled first). Of two starts racing, one write
    lands; the other's is refused, re-reads, and finds the winner's attempt — recorded before its claim — live.

    :param host: Where the slot and the attempts live.
    :param campaign_id: The campaign.
    :param scope_id: Its scope.
    :param attempt_id: The attempt claiming it, already recorded ``running`` with its lease.
    :return: ``None`` when the slot is claimed; otherwise the live attempt that holds it.
    :raises ConflictError: The slot kept changing under every attempt to claim it.
    """
    for _ in range(LEASE_WRITE_ATTEMPTS):
        slot, etag = host.storage.load_generation_slot_with_etag(campaign_id, scope_id)
        if slot is not None and slot.attempt_id != attempt_id and _live_attempt(host, slot.attempt_id, scope_id):
            return slot.attempt_id
        claim = EvalGenerationSlot(
            id=generation_slot_id(campaign_id), scope_id=scope_id, campaign_id=campaign_id, attempt_id=attempt_id
        )
        try:
            host.storage.claim_generation_slot(claim, if_match=etag)
        except ConflictError:
            # NOSILENT: another start wrote the slot first; the re-read names its attempt
            continue
        return None
    raise ConflictError(
        f"campaign '{campaign_id}''s generation slot kept changing", remedy="start the generation again"
    )


def refuse_sessions_on_a_page(format: ReportFormat, include_sessions: bool) -> None:
    """Refuse transcripts asked of a form a person reads: :func:`report_read`'s rule, which ``report_read``'s parameters
    hold too.

    :raises ValidationFailedError: ``include_sessions`` with a form other than ``json``.
    """
    if include_sessions and format != "json":
        raise ValidationFailedError(
            f"include_sessions adds a report document's transcripts, which only the json form carries; a {format} "
            "page is read by a person, and never holds a transcript",
            remedy="ask for format='json' with include_sessions, or leave include_sessions off for the page",
            parameters=("include_sessions", "format"),
        )


def report_read(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    format: ReportFormat,
    trials: TrialDetail = "table",
    static: bool = False,
    report_doc_id: str | None = None,
    include_sessions: bool = False,
) -> ReportDocument:
    """The campaign's report, serialized in one form — the same report the command line's ``report`` prints.

    What "the campaign's report" is has one answer, :func:`~threetears.evals.analysis.campaign_report`: its newest
    analysis that is not archived, else a code-only report of its evidence. ``basis`` on the result says which, and
    ``analysis_basis`` what wrote the analysis:

    - ``doc`` (the report writer, which ``analysis_generate`` runs): the page its stored report document draws on its
      own snapshot, its made line at its foot, read as a stored document is (a figure that no longer resolves prints
      ``—``, a block that no longer draws prints its values or its caption, with one note to regenerate); ``doc`` is
      the document, as ``report-doc/1`` JSON;
    - ``memo`` (the memo writer) or ``plan`` (the report planner), retired writers: the code-only page, its first
      screen saying in one line which retired writer wrote the analysis, and to regenerate it with
      ``analysis_generate``.

    A report document that no longer reads (its version, its model, or a snapshot gone or holding no bundle) reads as a
    retired writer's analysis does. None is ever refused, and ``needs_regeneration`` carries that one line, as the page prints it, then why in parentheses; the JSON body carries it too, so a stand-in never reads as a campaign never analysed.

    **The trials.** By default each aspect's trials section is the census line, the table of its failed and lost
    trials, each row naming its stored result (read one with ``result_get``), and the table of its passed trials;
    ``trials="all"`` adds each failed or lost trial's full record (what it asked, what the judge saw and said, and
    why), which is most of a large campaign's page. A report document's page draws none of them by default; with
    ``trials="all"`` each aspect's fold follows the document, closed, as its evidence record, every such trial's record
    in it, the document above it as it was stored. The JSON form carries no records either way.

    **Any stored version, and its transcripts** (the audit read). ``report_doc_id`` reads one of the campaign's report
    documents, not just the newest (:func:`~threetears.evals.analysis.service.report_doc_report`): its page, as above.
    ``include_sessions`` adds, to the JSON form's ``report_doc``, ``sessions``: every session that wrote it (the
    analyst's and each review round's), by name, each its stored ``eval_report_session`` document whole. Only the JSON
    form carries a transcript: a page a reader sees never holds one, so ``include_sessions`` with ``markdown`` or
    ``html`` is refused, saying to ask for ``json``.

    **Its log line.** Each read logs one ``eval.read_tier lens=report_read`` line
    (:func:`~threetears.evals.kernel.phase_log.phase_logged`), raised or not. ``render_ms`` is serializing the
    report in its form, the transcripts' read included when ``include_sessions`` adds them; ``fold_ms`` is the rest:
    finding and building the report (and assembling its bundles, on the code-only path) and reading its analysis,
    their other store reads included. A bundle assembly's read of results as readings charges ``store_ms`` and
    ``hydrate_ms``, and fills ``path`` and ``store_calls``, on its own line and on this one. ``runs_in`` and
    ``results_in`` are what the read's bundle assemblies took in, empty when it assembled none (a report document's
    page draws its stored snapshot).

    :param host: The host whose store holds the campaign.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param format: ``markdown``, ``html`` (one page, its charts drawn by the kit's inlined script; see ``static``) or
        ``json`` (the page's machine form: code's readings across the campaign's aspects, the call, each aspect's
        bundle by its fingerprint, as ``campaign.json`` beside a written page holds it, and ``report_doc``, the stored
        report document the page draws, or None).
    :param trials: ``table`` (the default) or ``all``, which adds each failed or lost trial's full record.
    :param static: For ``html``, the static page, for a host whose policy lets a page neither run nor load anything:
        no ``<script>``, no ``<link>``, the system faces, every chart its table of values. Markdown and JSON are
        the same either way.
    :param report_doc_id: One of the campaign's stored report documents, any version, to read in place of the
        campaign's report; None for the campaign's report.
    :param include_sessions: With ``json``, add the transcripts of the report document the page draws.
    :return: The report in that form.
    :raises NotFoundError: No campaign with that id in the scope; or no report document with ``report_doc_id`` in the
        scope, or one written for another campaign.
    :raises ValidationFailedError: ``include_sessions`` with a form other than ``json``; or the page refuses what it is
        laid out over, which no regeneration line stands in for.
    """
    refuse_sessions_on_a_page(format, include_sessions)
    with phase_logged("report_read", scope_id=scope_id, campaign_id=campaign_id):
        try:
            if report_doc_id is None:
                report = campaign_report(host, campaign_id, scope_id, trials=trials)
            else:
                report = report_doc_report(host, campaign_id, scope_id, report_doc_id, trials=trials)
        except RefusedInput as refused:
            # Not a page this version no longer reads (that reads code-only): a page refusing what it is laid out over,
            # which is the caller's to hear as the refusal it is.
            raise ValidationFailedError.refusing(refused) from refused
        analysis_id = report.analysis_id or report.unread_analysis_id
        analysis = get_analysis(host.storage, analysis_id, scope_id) if analysis_id is not None else None
        with charged("render"):
            body = serialize_report(report, format, static=static)
            if include_sessions and report.report_doc is not None:
                body = _with_sessions(host, report.json_document(), scope_id)
    return ReportDocument(
        campaign_id=campaign_id,
        basis=report.basis,
        analysis_id=analysis_id,
        analysis_basis=analysis.basis if analysis is not None else None,
        doc=dict(cast("dict[str, Any]", report.report_doc["doc"])) if report.report_doc is not None else None,
        needs_regeneration=report.needs_regeneration,
        draft=report.doc_page is not None and report.doc_page.draft,
        format=format,
        body=body,
    )


def _with_sessions(host: EvalHost, document: dict[str, object], scope_id: str) -> str:
    """The JSON form with every session of the report document it carries, under ``report_doc.sessions``. Blocking."""
    served = dict(cast("dict[str, Any]", document["report_doc"]))  # Any: the stored document's JSON
    sessions = host.storage.load_report_sessions(str(served["id"]), scope_id)
    served["sessions"] = {name: session.to_dict() for name, session in sessions.items()}
    return json.dumps({**document, "report_doc": served}, indent=2)


class ProposedBar(EvalBaseModel):
    """One bar a baseline proposes, for a person to adopt, tighten or leave.

    :ivar measure: The measure the bar is on, a host-declared one, or the judged dimension it is on.
    :ivar judged: Whether ``measure`` is a judged dimension: adopted, the bar is registered with ``judged=True``,
        and ``threshold`` is on the dimension's scale (a 1-5 mean, or a pass rate on 0-1).
    :ivar threshold: The proposed threshold, in the measure's unit.
    :ivar higher_is_better: Which side of ``threshold`` clears it.
    :ivar rationale: How the threshold was seeded from the incumbent's measurement.
    :ivar vacuous: Whether nothing could fail it — adopting it as written registers no standard.
    :ivar vacuous_reason: Why it is vacuous; ``None`` when it discriminates.
    """

    measure: str
    judged: bool
    threshold: float
    higher_is_better: bool
    rationale: str
    vacuous: bool
    vacuous_reason: str | None


class BarProposals(EvalBaseModel):
    """What a baseline campaign, or a schedule's window, proposes as its behavior's bars. Read-only: nothing here is
    registered.

    :ivar campaign_id: The baseline campaign measured; None for a schedule's window.
    :ivar behavior: The behavior every proposal governs: the campaign's, or the one the schedule's bars name.
    :ivar variant_key: The incumbent: the baseline's one cell, or the window's one arm.
    :ivar proposals: One per declared measure with a better end that could be seeded, in measure-name order, then
        one per judged dimension that could be, in dimension order.
    :ivar not_proposed: ``{reading: why}`` for every reading the cell carries that no bar could be proposed on.
    :ivar schedule: The schedule whose window was measured; None for a campaign.
    :ivar window_run_ids: The window's runs, oldest first; empty for a campaign.
    :ivar window_size: The completed runs the window pools when full; 0 for a campaign.
    """

    campaign_id: str | None
    behavior: str
    variant_key: str
    proposals: list[ProposedBar]
    not_proposed: dict[str, str]
    schedule: str | None = None
    window_run_ids: list[str] = Field(default_factory=list)
    window_size: int = 0


def refuse_a_baseline_not_named_once(campaign_id: str | None, schedule: str | None) -> None:
    """Refuse a proposal naming no baseline, or two: :func:`bars_propose`'s rule, which ``bars_propose``'s parameters
    hold too.

    :raises ValidationFailedError: Neither or both of ``campaign_id`` and ``schedule`` are named.
    """
    if (campaign_id is None) == (schedule is None):
        raise ValidationFailedError(
            "bars are proposed from a baseline campaign or from a schedule's window, and "
            + ("neither was named" if campaign_id is None else "both were named"),
            remedy="name exactly one of campaign_id and schedule",
            parameters=("campaign_id", "schedule"),
        )


def bars_propose(
    host: EvalHost, campaign_id: str | None, scope_id: str, *, schedule: str | None = None
) -> BarProposals:
    """Propose a bar on every measure and judged dimension a single-cell baseline campaign, or a schedule's window,
    measured its incumbent on.

    From a campaign, :func:`~threetears.evals.analysis.bar_proposals.propose_bars`, read through. From a schedule (by
    name), :func:`~threetears.evals.ops.schedule_bars.schedule_window_proposals`: seeded on the reading the schedule's
    bars are read by, its latest window's results each read as its own case, and registered under the behaviour its
    bars name; the bar to gate a schedule with, since one seeded on a campaign's case-clustered interval sits too low
    to catch a 15-point drop most of the time. Either way each proposal is seeded from the incumbent's measured
    interval and flagged vacuous where nothing could fail it, and every reading nothing could be proposed on is named
    with why. **Nothing is registered**: a bar reaches a registry only when a person writes it into the host's
    registrations, since :class:`~threetears.evals.kernel.host.BarRegistry` has no mutation API.

    :param host: The host whose measures, bars and store this reads.
    :param campaign_id: The baseline campaign; None when ``schedule`` is named.
    :param scope_id: The scope it lives in.
    :param schedule: The schedule whose window is the baseline, by name; None when ``campaign_id`` is named.
    :return: The proposals.
    :raises NotFoundError: No campaign with that id, or no schedule of that name, in the scope.
    :raises ValidationFailedError: Neither or both of ``campaign_id`` and ``schedule`` are named; the campaign
        measured no cell or more than one, or the schedule's window holds more than one arm (a baseline is one
        configuration under one rig); or the schedule names no behaviour for its bars or has no completed run.
    """
    refuse_a_baseline_not_named_once(campaign_id, schedule)
    proposed: BaselineBarProposals
    if campaign_id is not None:
        proposed = propose_bars(host, campaign_id, scope_id=scope_id)
    else:
        assert schedule is not None  # refuse_a_baseline_not_named_once: exactly one is named
        proposed = schedule_window_proposals(host, schedule, scope_id)
    return BarProposals(
        campaign_id=proposed.campaign_id,
        behavior=proposed.behavior,
        variant_key=proposed.variant_key,
        proposals=[
            ProposedBar(
                measure=proposal.bar.measure,
                judged=proposal.bar.judged,
                threshold=proposal.bar.threshold,
                higher_is_better=proposal.bar.higher_is_better,
                rationale=proposal.bar.rationale,
                vacuous=proposal.vacuous,
                vacuous_reason=proposal.reason or None,
            )
            for proposal in proposed.proposals
        ],
        not_proposed=dict(proposed.not_proposed),
        schedule=proposed.schedule,
        window_run_ids=list(proposed.window_run_ids),
        window_size=proposed.window_size,
    )


def bar_proposals_text(proposals: BarProposals) -> str:
    """Proposals as a person reads them: each bar with its seed and any vacuity, then what was not proposed."""
    source = (
        f"schedule {proposals.schedule}'s window of {len(proposals.window_run_ids)} of {proposals.window_size} "
        "completed runs, each result read as its own case"
        if proposals.schedule is not None
        else f"baseline campaign {proposals.campaign_id}"
    )
    lines = [
        f"bar proposals for behavior {proposals.behavior!r} from {source} (incumbent {proposals.variant_key}); "
        "nothing is registered — adopt a bar by writing it into the host's registrations"
    ]
    forms = PageForms.off_page()
    for bar in proposals.proposals:
        side = ">=" if bar.higher_is_better else "<="
        flag = f" — VACUOUS, do not adopt as written: {bar.vacuous_reason}" if bar.vacuous else ""
        judged = " (judged: register it with judged=True)" if bar.judged else ""
        # one line: a figure printed by the lone figure rule holds no line break
        lines.append(f"- {bar.measure} {side} {forms.lone(bar.threshold).text}{judged}{flag}")
        lines.append(f"  seeded from {bar.rationale}")
    if not proposals.proposals:
        lines.append("- no bar could be proposed")
    for reading, why in sorted(proposals.not_proposed.items()):
        lines.append(f"- not proposed on {reading}: {why}")
    return "\n".join(lines)


def analysis_delete(host: EvalHost, analysis_id: str, scope_id: str, *, confirm: str | None) -> AnalysisDeleted:
    """Destroy a stored analysis — its insights stay; archive is the reversible answer.

    :param host: The host whose store holds the analysis.
    :param analysis_id: The analysis.
    :param scope_id: The scope it lives in.
    :param confirm: Must echo ``analysis_id``.
    :return: What was removed.
    :raises NotFoundError: No analysis with that id in the scope — refused before ``confirm`` is read.
    :raises ValidationFailedError: ``confirm`` does not echo the id.
    :raises StorageError: The delete failed.
    """
    removed = delete_analysis(host.storage, get_analysis(host.storage, analysis_id, scope_id), confirm=confirm)
    return AnalysisDeleted(analysis_id=removed["analysis_id"], campaign_id=removed["campaign_id"])


def insights_list(
    host: EvalHost,
    scope_id: str,
    *,
    subject_id: str | None = None,
    source_campaign_id: str | None = None,
    cursor: str | None = None,
    limit: int = LIST_PAGE_SIZE,
) -> InsightListing:
    """One page of the scope's insight ledger, newest observation first, each with where it stands, and the next page's
    cursor.

    Both filters match ids exactly, and an id that matches nothing is an answer (that campaign minted no insights), not
    a refusal.

    :param host: The host whose store holds the ledger.
    :param scope_id: The scope whose ledger is read.
    :param subject_id: Only insights about this subject.
    :param source_campaign_id: Only insights an analysis of this campaign minted.
    :param cursor: The ``next`` of the page before; None reads the first page. It is bound to both filters.
    :param limit: The insights a page reads, 1 to :data:`~threetears.evals.kernel.list_pages.LIST_PAGE_MAX`.
    :return: The page.
    :raises ValidationFailedError: ``cursor`` is not one ``insights_list`` returned under these filters, or ``limit``
        is out of range.
    """
    filters = {"subject_id": subject_id, "source_campaign_id": source_campaign_id}
    insights, after = host.storage.query_insights_page(
        scope_id,
        limit=check_page_limit(limit),
        after=None if cursor is None else decode_list_cursor("insights_list", filters, cursor),
        subject_id=subject_id,
        source_campaign_id=source_campaign_id,
    )
    standing = _insight_standing(host, insights, scope_id)
    return InsightListing(
        subject_id=subject_id,
        source_campaign_id=source_campaign_id,
        filters=describe_insight_id_filters(subject_id, source_campaign_id),
        insights=[
            InsightLine(
                id=insight.id,
                subject_id=insight.subject_id,
                statement=insight.statement,
                confidence=insight.confidence,
                scope=insight.scope,
                observed_at=insight.observed_at,
                source_campaign_id=insight.source_campaign_id,
                source_analysis_id=insight.source_analysis_id,
                standing=_standing_of(insight, standing),
            )
            for insight in insights
        ],
        next=None if after is None else encode_list_cursor("insights_list", filters, *after),
    )


def insight_get(host: EvalHost, insight_id: str, scope_id: str) -> InsightDetail:
    """One insight in full: everything stored on it, and where it stands.

    :param host: The host whose store holds the ledger.
    :param insight_id: The insight.
    :param scope_id: The scope it lives in.
    :return: The insight and its standing.
    :raises NotFoundError: No insight with that id in the scope.
    """
    insight = host.storage.load_insight(insight_id, scope_id)
    if insight is None:
        raise NotFoundError("insight", insight_id, remedy=FIND_INSIGHT)
    return InsightDetail(insight=insight, standing=_standing_of(insight, _insight_standing(host, [insight], scope_id)))


def insight_delete(host: EvalHost, insight_id: str, scope_id: str, *, confirm: str | None) -> InsightDeleted:
    """Destroy one insight — the intended answer to a wrong one, since an insight has no archive.

    A live insight is fed to every later generation over its subject as prior context, so a wrong one keeps
    steering analyses until it is gone (:func:`~threetears.evals.run.curation.delete_insight`). Archiving its analysis
    retracts every insight that analysis minted; this removes one.

    :param host: The host whose store holds the ledger.
    :param insight_id: The insight.
    :param scope_id: The scope it lives in.
    :param confirm: Must echo ``insight_id``.
    :return: What was removed.
    :raises NotFoundError: No insight with that id in the scope — refused before ``confirm`` is read.
    :raises ValidationFailedError: ``confirm`` does not echo the id.
    :raises StorageError: The delete failed.
    """
    removed = delete_insight(host.storage, insight_id, scope_id, confirm=confirm)
    return InsightDeleted(insight_id=removed["insight_id"], source_campaign_id=removed["source_campaign_id"])


__all__ = [
    "CAMPAIGN_RECORD_ACTION",
    "ReportWriterCall",
    "AnalysisDeleted",
    "AnalysisGenerationEstimate",
    "AnalysisLine",
    "AnalysisListing",
    "BarProposals",
    "CampaignCallLine",
    "CampaignChanges",
    "CampaignDefinition",
    "CampaignLine",
    "CampaignListing",
    "InsightDeleted",
    "InsightDetail",
    "InsightLine",
    "InsightListing",
    "InsightStandingName",
    "ProposedBar",
    "ReportDocument",
    "UndescribableArmsLine",
    "UndescribableArmsListing",
    "analyses_list",
    "analyses_undescribable",
    "analysis_archive",
    "analysis_delete",
    "analysis_estimate",
    "analysis_generate",
    "bar_proposals_text",
    "bars_propose",
    "campaign_archive",
    "campaign_create",
    "campaign_record",
    "campaign_disposition",
    "ArmDispositionLine",
    "campaign_runs_add",
    "campaign_runs_remove",
    "campaign_update",
    "campaigns_list",
    "insight_delete",
    "insight_get",
    "insights_list",
    "link_written_report",
    "report_read",
]
