"""The engine's own actions, each a thin binding of one operation to its parameters, class and rendering.

The actions are named as the operations they call (:mod:`threetears.evals.ops`), and each parameter is
declared once, as an annotated type below, so a name means one thing on every action that takes it —
which :meth:`~threetears.evals.actions.catalogue.ActionCatalogue.mount` holds.

The scope is never a parameter: it is the :class:`~threetears.evals.actions.catalogue.Caller`'s, which
the host resolves for every call. A synchronous operation runs on the host's blocking executor, so a
storage round-trip never stalls the loop a transport serves calls on.
"""

from __future__ import annotations

import re
import uuid
from functools import partial
from hashlib import sha256
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Literal, get_args

from datetime import datetime

from pydantic import AwareDatetime, Field, ValidationError, model_validator
from pydantic.fields import FieldInfo

from threetears.evals.kernel.remedies import FIND_JUDGE_CONFIG, SCHEMA_REMEDY
from threetears.evals.actions import render
from threetears.evals.actions.analyst import analyst_actions
from threetears.evals.actions.blind_reads import blind_read_actions
from threetears.evals.actions.label_queue import label_queue_actions
from threetears.evals.actions.claim_reads import claim_read_actions
from threetears.evals.actions.catalogue import Action, ActionCatalogue, Caller, ConformanceStage
from threetears.evals.actions.params import (
    AnalysisId,
    CampaignId,
    Limit,
    NullIsAValue,
    Offset,
    PageCursor,
    refused_as_input,
)
from threetears.evals.actions.report_writing import campaign_report_writer
from threetears.evals.kernel.analyst_gap import GapDigest
from threetears.evals.kernel.list_pages import LIST_PAGE_SIZE
from threetears.evals.ops.analyst import analyst_gaps_list
from threetears.evals.schema import EvalRunStatus
from threetears.evals.kernel import EvalStorage, RefusedInput, ResultOutcome, ValidationFailedError
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema import KnownOutOfRunPurpose
from threetears.evals.schema.reading_states import AttestableCoordinate
from threetears.evals.ops.analysis import CAMPAIGN_DISPOSITION_ACTION, CAMPAIGN_NAME_CHARS, CAMPAIGN_RECORD_ACTION
from threetears.evals.ops.analysis import (
    campaigns_list_after,
    refuse_a_baseline_not_named_once,
    refuse_a_definition_of_no_aspect,
    refuse_a_misnamed_decider,
    refuse_an_unsayable_change,
    refuse_sessions_on_a_page,
)
from threetears.evals.ops.campaign_closure import BUILT_BY_FORM, checked_built_by, refuse_an_unreadable_cursor
from threetears.evals.ops.lenses import (
    read_predicted_cost,
    refuse_an_export_start_no_page_has,
    refuse_launched_runs_without_an_estimate,
)
from threetears.evals.ops.runs import runs_list_after, runs_list_filters
from threetears.evals.run.launch import refuse_a_case_set_beside_variations, refuse_monitoring_without_a_schedule
from threetears.evals.ops import (
    EXPORT_PAGE_RESULTS,
    CampaignExport,
    campaign_export,
    SweepArguments,
    SweepSettings,
    sweep_launch,
    AnalysisDeleted,
    CaseSetLine,
    CaseSetListing,
    CaseSetMint,
    case_set_mint,
    case_sets_list,
    AnalysisGenerationEstimate,
    AnalysisLine,
    AnalysisListing,
    BarProposals,
    CampaignChanges,
    CampaignDefinition,
    ArmDispositionLine,
    CampaignCallLine,
    CampaignLine,
    CampaignListing,
    LaunchEstimate,
    EvalSummary,
    FrontierResult,
    HistoryResult,
    InsightDeleted,
    InsightDetail,
    JudgeConfigListing,
    InsightListing,
    JobsStarted,
    JobStatus,
    JudgeRepeatAgreement,
    LaunchArguments,
    OpsHost,
    OutOfRunSpendReport,
    PivotTable,
    ReportDocument,
    JudgeCaseAuthor,
    JudgeCasesFreeze,
    JudgeTemplateCreate,
    JudgeProfileListing,
    JudgeProfileRecording,
    JudgeProfilesRecord,
    ResultDetail,
    ResultListing,
    ResultPart,
    ResultRated,
    RunDeleted,
    RunLine,
    RunListing,
    UnreadableRunsListing,
    RunsBisected,
    RunsCompared,
    ScoreExport,
    TemplateLine,
    TemplateListing,
    UndescribableArmsListing,
    analyses_list,
    analyses_undescribable,
    analysis_estimate,
    analysis_generate,
    bars_propose,
    campaign_create,
    campaign_disposition,
    campaign_record,
    campaign_runs_add,
    campaign_runs_remove,
    campaign_update,
    campaigns_list,
    insight_delete,
    insight_get,
    insights_list,
    job_cancel,
    job_poll,
    job_resume,
    run_job_id,
    judge_drift_check,
    judge_repeat,
    judge_repeat_agreement,
    judge_repeat_estimate,
    judge_second,
    judge_second_estimate,
    judge_temperature,
    judge_temperature_estimate,
    launch_estimate,
    report_read,
    judge_case_author,
    judge_cases_freeze,
    judge_configs_list,
    judge_template_create,
    judge_profiles_list,
    judge_profiles_record,
    result_get,
    result_rate,
    result_rate_person,
    results_list,
    run_label,
    run_delete,
    run_get,
    run_launch,
    runs_compare,
    runs_list,
    runs_unreadable,
    scope_export,
    scope_frontier,
    scope_history,
    scope_out_of_run_spend,
    scope_pivot,
    templates_list,
    frontier_text,
    out_of_run_spend_text,
)
from threetears.evals.ops.analysis import analysis_archive
from threetears.evals.ops.analysis import analysis_delete
from threetears.evals.ops.analysis import campaign_archive
from threetears.evals.ops.runs import run_archive
from threetears.evals.ops.lenses import runs_bisect
from threetears.evals.ops.analysis import bar_proposals_text
from threetears.evals.ops.lenses import estimate_text
from threetears.evals.ops.lenses import history_text
from threetears.evals.ops.lenses import pivot_text
from threetears.evals.ops.lenses import runs_bisected_text
from threetears.evals.ops.lenses import runs_compared_text
from threetears.evals.kernel.declaration import Disposition, Margin, OverriddenBar
from threetears.evals.ops.analysis import MEMBERSHIP_ASPECT_DESCRIPTION
from threetears.evals.ops.cases import CaseRenamed, case_rename
from threetears.evals.ops.judge_cases import JUDGE_CASE_AUTHOR_ACTION, JudgeCaseListing, judge_cases_list
from threetears.evals.ops.report_writer.writer_bank import (
    MintedWriterCase,
    WriterCaseMint,
    WriterCaseState,
    WriterSplit,
    WriterTemplateCreate,
    writer_case_archive,
    writer_case_mint,
    writer_template_create,
)
from threetears.evals.ops.report_writer.writer_pairwise import writer_pairwise
from threetears.evals.ops.report_writer.writer_promotion import WriterPromotion, writer_promotion
from threetears.evals.ops.runs import PERSON_DESCRIPTION, RESULT_RATE_PERSON_ACTION
from threetears.evals.kernel.host.eval_host import EvalHost
from threetears.evals.kernel.identity import resolve_variant_identity
from threetears.evals.schema.models import (
    RUN_LABELS_MAX,
    ClaimCriterion,
    ClaimEvidence,
    EvalTrace,
    JudgedArtifact,
    JudgeEvidence,
    PageBudget,
    RepairBudget,
    SecondJudge,
    SpendMode,
    eval_trace_doc_id,
)
from threetears.evals.schema import Segment
from threetears.evals.kernel.claims.cuts import cut_of
from threetears.evals.kernel.template_content import run_template_digest
from threetears.evals.ops.jobs import AdmittedJob, start_job
from threetears.evals.run.ceilings import CeilingRaisedError, refuse_raised_ceiling
from threetears.evals.run.job_work import DEFAULT_ACTION_JOB_BUDGET_S, action_job_work
from threetears.evals.kernel.judge_temperature import DEFAULT_TEMPERATURE_REPEATS, TemperatureSelection
from threetears.evals.run.remeasure import attest_served_model
from threetears.evals.run import (
    Attested,
    ClaimsDefinition,
    JudgeCaseFreezeReport,
    JudgeRepeatEstimate,
    JudgeTemperatureEstimate,
    Regrade,
    Remeasure,
    ResumableJobs,
    SecondJudgeEstimate,
    attest_measure_definitions,
    regrade,
    remeasure_run,
    resumable_jobs,
    run_blocking,
)

#: The name the claims re-grade's action, and its job record, go by.
_REGRADE_CLAIMS_ACTION = "result_regrade_claims"

# --- the parameters, each declared once ---------------------------------------------------------------

RunId = Annotated[str, Field(min_length=1, description="A run's id, as runs_list or a launch's job names it.")]
# The launch's own two, taken from its one declaration so an action naming a template or a subject means the
# same thing a launch does.
TemplateId = Annotated[str, LaunchArguments.model_fields["template_id"]]
SubjectId = Annotated[str, LaunchArguments.model_fields["subject_id"]]
ResultId = Annotated[str, Field(min_length=1, description="A result's id, as results_list names it.")]
InsightId = Annotated[str, Field(min_length=1, description="An insight's id, as insights_list names it.")]
JobId = Annotated[
    str, Field(min_length=1, description="A job's id, exactly as the action that started it returned it.")
]
RunStatus = Annotated[EvalRunStatus | None, Field(description="List only runs with this stored status.")]
IncludeArchived = Annotated[bool, Field(description="List archived records too; they are left out by default.")]
Archived = Annotated[bool, Field(description="The state to set: true retires the record, false restores it.")]
Reason = Annotated[str | None, Field(description="Why, recorded on a cancelled run.")]
Confirm = Annotated[str, Field(description="Must echo the id of what is destroyed, exactly.")]
ArchiveReason = Annotated[
    str | None,
    Field(
        description="Why the record is archived (an analysis shown false or superseded, a writer case "
        "that can no longer measure anything); cleared on restore."
    ),
]
WriterCaseId = Annotated[
    str,
    Field(min_length=1, description="A writer case's id, the test_case_id writer_case_mint returned."),
]
Name = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            f"The campaign's name, as an operator reads it in a list: at most {CAMPAIGN_NAME_CHARS} characters. Put the "
            "detail (the arms, the round, the case count) in question or description, never in the name."
        ),
        # Stated in the schema for a client's form; the operation enforces it, with its remedy.
        json_schema_extra={"maxLength": CAMPAIGN_NAME_CHARS},
    ),
]
Behavior = Annotated[str, Field(min_length=1, description="Which aspect of the subject is under test.")]
Description = Annotated[str, Field(description="A longer description of the campaign.")]
RunIds = Annotated[
    list[str],
    Field(description="Runs, by id, as runs_list names them; every one in the caller's scope."),
]
WriterModel = Annotated[
    str | None,
    Field(
        description="The report writer's model; omitted for the host's. A model outside the host's allowed "
        "writers is refused before anything is spent."
    ),
]
Format = Annotated[
    Literal["markdown", "json", "html"],
    Field(
        description="The report's form: markdown, json (the schema's form), html (one page; its one "
        "script is the kit's, which draws its charts)."
    ),
]
Static = Annotated[
    bool,
    Field(
        description="With html, the static page, for a host whose policy lets a page neither run nor load anything: "
        "no script and no link, the system's fonts, and every chart shown as its table of values. Markdown and json "
        "are the same either way."
    ),
]
Trials = Annotated[
    Literal["table", "all"],
    Field(
        description=(
            "How much of each failed or lost trial the report lays out: table (the default) is the census line and "
            "one row per such trial naming its stored result, read with result_get; all adds each one's full record "
            "(what it asked, what the judge saw and said, and why). JSON carries no records either way."
        )
    ),
]
RowFactor = Annotated[
    str,
    Field(
        min_length=1,
        description="The coordinate the rows are: a declared one (model, template_id, ...) or a lever the host registers.",
    ),
]
ColumnFactor = Annotated[
    str,
    Field(
        min_length=1,
        description="The coordinate the columns are; a pooled ranking across the rows is checked for reversal on it.",
    ),
]
Metric = Annotated[str | None, Field(description="The measure to read; omitted reads the composite score.")]
Weighting = Annotated[
    str | None, Field(description="How a cell averages its observations; omitted takes equal per scenario.")
]
SubjectFilter = Annotated[
    str | None, Field(description="Read only this subject's runs or insights; omitted reads every subject.")
]
CampaignFilter = Annotated[
    str | None,
    Field(description="List only the insights this campaign's analyses minted, by id; omitted lists every campaign's."),
]
RunStatusFilter = Annotated[
    EvalRunStatus | Literal["all"],
    Field(
        description="Read only runs with this status, or 'all'. Completed unless named: a run still going is still "
        "adding results."
    ),
]
PredictedCost = Annotated[
    dict[str, Any] | None,
    Field(
        description="A cost pivot's plan: the structured result launch_estimate returned before these runs. The "
        "cell at each priced arm's model and template then shows its predicted cost beside the cost observed."
    ),
]
MinAbsoluteChange = Annotated[
    float,
    Field(description="The smallest move a regression flag counts, in the measure's unit; 0 lets the test decide."),
]
MinRelativeChange = Annotated[
    float,
    Field(description="The smallest move from the baseline a flag counts, as a fraction; 0 lets the test decide."),
]
ExportFormat = Annotated[
    Literal["csv", "json"],
    Field(
        description="The export's form: csv (flat rows, a column per lever) or json (the rows and what was left out)."
    ),
]
ExportRunIds = Annotated[
    list[str] | None,
    Field(
        description="Export only these runs, archived ones included since they are named; omitted exports all. "
        "Named runs past one page's ceiling are paged as the scope is, the pages holding the named runs alone: "
        "follow page.next_after_run_id (and page.next_after_case_id inside a run past the ceiling, so one named run "
        "past it is paged by its cases), naming the runs again (page.named_run_ids)."
    ),
]
ExportAfterRunId = Annotated[
    str | None,
    Field(
        min_length=1,
        description="The previous page's page.next_after_run_id: read the export page that starts after that run, or "
        "inside it with export_after_case_id; omitted reads the first page.",
    ),
]
ExportAfterCaseId = Annotated[
    str | None,
    Field(
        min_length=1,
        description="The previous page's page.next_after_case_id, beside export_after_run_id: read the page of that "
        "run that starts after this case of it; omitted starts at the run after it.",
    ),
]
# The condition's values spelled out rather than the enum itself, which would nest a definition in a flat
# parameter list; the handler reads it back as the enum, so a value the enum lacks fails there, loudly.
ConditionFilter = Annotated[
    Literal["ok", "candidate_fail", "infra_exclude"] | None,
    Field(
        description="List only results in this condition: ok (delivered, scored), candidate_fail (scored as a hard "
        "fail) or infra_exclude (a harness fault, in no aggregate)."
    ),
]
#: The rows one ``results_list`` page holds unless the caller asks for fewer (the most it may ask for is ``Limit``'s):
#: a page is read into an agent's context, and a run of a few hundred cases at k=3 is a thousand rows.
_RESULTS_PAGE_DEFAULT = 50
CaseCount = Annotated[
    int | None,
    Field(ge=1, description="A case count to price each planned arm at in place of its plan's, for a what-if grid."),
]


class NoParams(EvalBaseModel):
    """An action that takes nothing but the caller's scope."""


class RunsListParams(EvalBaseModel):
    """``runs_list``."""

    status: RunStatus = None
    include_archived: IncludeArchived = False
    label: Annotated[
        str | None, Field(description="List only runs carrying this label (run_label sets them); every run if unset.")
    ] = None
    spend_mode_filter: Annotated[
        SpendMode | Literal["not_stated"] | None,
        Field(
            description="List only runs whose launch stated this spend mode; not_stated lists the runs stored before "
            "a launch recorded one. Every run if unset."
        ),
    ] = None
    cursor: PageCursor = None
    limit: Limit = LIST_PAGE_SIZE

    @model_validator(mode="after")
    def _a_cursor_of_this_walk(self) -> RunsListParams:
        """Refuse a cursor no page of this listing under these filters returned, as the listing does: it reads nothing.

        :raises RefusedInput: The cursor does not decode, is another listing's, or was read with other filters.
        """
        refused_as_input(
            lambda: runs_list_after(
                runs_list_filters(
                    status=self.status,
                    include_archived=self.include_archived,
                    label=self.label,
                    spend_mode=self.spend_mode_filter,
                ),
                self.cursor,
            ),
            parameters=("cursor",),
        )
        return self


class RunsUnreadableParams(EvalBaseModel):
    """``runs_unreadable`` — the caller's scope is the whole question, so it takes nothing."""


class RunParams(EvalBaseModel):
    """An action over one run."""

    run_id: RunId


class ResultsListParams(EvalBaseModel):
    """``results_list``."""

    run_id: RunId
    condition_filter: ConditionFilter = None
    offset: Offset = 0
    limit: Limit = _RESULTS_PAGE_DEFAULT


class ResultGetParams(EvalBaseModel):
    """``result_get``."""

    result_id: ResultId
    part: Annotated[
        ResultPart,
        Field(
            description="Which part of the stored trace to return: record (the output the kind stored, its call "
            "ledger and end state, beside the result), judge (what the judge was sent) or spans (the stored spans)."
        ),
    ] = "record"


class RunLaunchParams(LaunchArguments):
    """``run_launch`` — the launch's own arguments, declared once on :class:`~threetears.evals.ops.LaunchArguments`.

    Derived rather than restated, so a field the operation gains is a parameter the action offers, with the
    one description and the one bound, and cannot silently take its default on every launch an agent makes.
    """

    @model_validator(mode="after")
    def _a_launch_an_action_can_make(self) -> RunLaunchParams:
        """Refuse what the launch refuses of its arguments alone: a case set beside cases to generate, and the
        monitoring spend mode, which only a schedule's tick launches in (an action is no schedule's tick).

        :raises RefusedInput: Naming which.
        """
        refused_as_input(
            lambda: refuse_a_case_set_beside_variations(self.case_set, self.n_variations),
            parameters=("case_set_name", "n_variations"),
        )
        refused_as_input(
            lambda: refuse_monitoring_without_a_schedule(self.spend_mode, None), parameters=("spend_mode",)
        )
        return self


class JobParams(EvalBaseModel):
    """``job_poll``."""

    job_id: JobId


class JobCancelParams(EvalBaseModel):
    """``job_cancel``."""

    job_id: JobId
    reason: Reason = None


class JobResumeParams(EvalBaseModel):
    """``job_resume``."""

    job_id: JobId
    # The launch's own cap, so the name means one thing on the tool: a resume's cap is held to the host's ceiling as a
    # launch's is.
    max_cost_usd: Annotated[float | None, LaunchArguments.model_fields["max_cost_usd"]] = None


class RunArchiveParams(EvalBaseModel):
    """``run_archive``."""

    run_id: RunId
    archived: Archived = True


class RunLabelParams(EvalBaseModel):
    """``run_label``."""

    run_id: RunId
    run_labels: list[str] = Field(
        max_length=RUN_LABELS_MAX,
        description=(
            "The run's labels, replacing any it has; [] clears them. Each 1 to 64 characters, stored sorted and "
            "each once. A label names the run (a baseline, a production snapshot) and moves no key or fingerprint."
        ),
    )


class SweepLaunchParams(SweepSettings):
    """``sweep_launch`` — a sweep's shared settings, declared once on :class:`~threetears.evals.ops.SweepSettings`, and its arms."""

    arms: list[dict[str, Any]] = Field(
        min_length=1,
        description="The arms, in the order they launch and take their turns: each {model, label?, overlays?, "
        "apparatus_settings?, judge_model?, simulator_model?} — its own model and what it sets differently from its "
        "siblings.",
    )

    def arguments(self) -> SweepArguments:
        """The operation's arguments, its arms read as the arms it launches.

        :return: The sweep.
        :raises ValidationError: An arm does not read as one, two arms are one condition or share a label, or a case
            set is named without its version; never for parameters that validated, whose validator builds it.
        """
        return SweepArguments.model_validate(self.model_dump())

    @model_validator(mode="after")
    def _a_sweep_an_action_can_launch(self) -> SweepLaunchParams:
        """Refuse what the sweep refuses of its arguments alone: arms its arguments do not read (one that is no arm,
        two that are one condition or share a label), a case set without its version, and the monitoring spend mode,
        which only a schedule's tick launches in (an action is no schedule's tick).

        :raises RefusedInput: Naming which.
        """
        try:
            self.arguments()
        except ValidationError as invalid:
            first = invalid.errors()[0]
            raise RefusedInput(
                f"invalid sweep: {first['msg']} ({first['loc']})",
                remedy=SCHEMA_REMEDY,
                parameters=(str(first["loc"][0]),) if first["loc"] else ("arms", "case_set_name", "case_set_version"),
            ) from invalid
        refused_as_input(
            lambda: refuse_monitoring_without_a_schedule(self.spend_mode, None), parameters=("spend_mode",)
        )
        return self


class CaseSetMintParams(CaseSetMint):
    """``case_set_mint`` — the operation's own arguments, declared once on :class:`~threetears.evals.ops.CaseSetMint`."""


class CaseSetsListParams(EvalBaseModel):
    """``case_sets_list``."""

    case_set_filter: Annotated[str | None, Field(min_length=1, description="List only this case set's versions.")] = (
        None
    )


class AnalysesUndescribableParams(EvalBaseModel):
    """``analyses_undescribable`` — the caller's scope is the whole question, so it takes nothing."""


class CampaignsListParams(EvalBaseModel):
    """``campaigns_list``."""

    include_archived: IncludeArchived = False
    cursor: PageCursor = None
    limit: Limit = LIST_PAGE_SIZE

    def archived(self) -> bool | None:
        """The listing's archive filter: every campaign with ``include_archived``, else only the active ones."""
        return None if self.include_archived else False

    @model_validator(mode="after")
    def _a_cursor_of_this_walk(self) -> CampaignsListParams:
        """Refuse a cursor no page of this listing under this filter returned, as the listing does: it reads nothing.

        :raises RefusedInput: The cursor does not decode, is another listing's, or was read with another filter.
        """
        refused_as_input(lambda: campaigns_list_after(self.archived(), self.cursor), parameters=("cursor",))
        return self


class CampaignCreateParams(EvalBaseModel):
    """``campaign_create`` — the operation's own definition: question, arms, aspects, floors and adoption."""

    name: Name
    subject_id: SubjectId
    behavior: Behavior
    description: Description = ""
    question: Annotated[str, CampaignDefinition.model_fields["question"]] = ""
    campaign_arms: Annotated[list[dict[str, Any]], CampaignDefinition.model_fields["arms"]] = Field(
        default_factory=list
    )
    aspects: Annotated[list[dict[str, Any]], CampaignDefinition.model_fields["aspects"]] = Field(default_factory=list)
    floors: Annotated[list[dict[str, Any]], CampaignDefinition.model_fields["floors"]] = Field(default_factory=list)
    margins: Annotated[dict[str, Margin], CampaignDefinition.model_fields["margins"]] = Field(default_factory=dict)
    primary_readings: Annotated[dict[str, list[str]], CampaignDefinition.model_fields["primary_readings"]] = Field(
        default_factory=dict
    )
    pass_checks: Annotated[dict[str, list[str]], CampaignDefinition.model_fields["pass_checks"]] = Field(
        default_factory=dict
    )
    aspects_from: Annotated[list[str | dict[str, str]], CampaignDefinition.model_fields["aspects_from"]] = Field(
        default_factory=list
    )
    volume_per_month: Annotated[float | None, CampaignDefinition.model_fields["volume_per_month"]] = None
    exploratory: Annotated[bool, CampaignDefinition.model_fields["exploratory"]] = False

    @model_validator(mode="after")
    def _an_aspect_is_named_or_adopted(self) -> CampaignCreateParams:
        """Refuse a create that names no aspect and adopts none, as the create does.

        :raises RefusedInput: ``aspects`` and ``aspects_from`` are both empty.
        """
        refused_as_input(
            lambda: refuse_a_definition_of_no_aspect(self.aspects, self.aspects_from),
            parameters=("aspects", "aspects_from"),
        )
        return self


class CampaignUpdateParams(EvalBaseModel):
    """``campaign_update`` — the operation's own changes (:class:`~threetears.evals.ops.CampaignChanges`), each only when given."""

    campaign_id: CampaignId
    name: Annotated[
        str | None,
        Field(
            min_length=1,
            description=CampaignCreateParams.model_fields["name"].description,
            json_schema_extra={"maxLength": CAMPAIGN_NAME_CHARS},
        ),
    ] = None
    description: Annotated[
        str | None, Field(description=CampaignCreateParams.model_fields["description"].description)
    ] = None
    question: Annotated[str | None, CampaignChanges.model_fields["question"]] = None
    aspects: Annotated[list[dict[str, Any]] | None, CampaignChanges.model_fields["aspects"]] = None
    floors: Annotated[list[dict[str, Any]] | None, CampaignChanges.model_fields["floors"]] = None
    short_names: Annotated[dict[str, str | None] | None, CampaignChanges.model_fields["short_names"]] = None
    arm_short_names: Annotated[dict[str, str | None] | None, CampaignChanges.model_fields["arm_short_names"]] = None
    campaign_arms: Annotated[list[dict[str, Any]] | None, CampaignChanges.model_fields["arms"]] = None
    volume_per_month: Annotated[float | None, CampaignChanges.model_fields["volume_per_month"]] = None
    exploratory: Annotated[bool, CampaignChanges.model_fields["exploratory"]] = False
    control_from_run_id: Annotated[str | None, CampaignChanges.model_fields["control_from_run_id"], NullIsAValue()] = (
        None
    )

    def changes(self) -> CampaignChanges:
        """The operation's changes: only what the caller sent, so an omitted field is left as stored and a null
        ``control_from_run_id`` clears the control; ``campaign_arms`` as the operation's ``arms``, since a sweep's
        ``arms`` on the tool are launch specs.

        :return: The changes.
        """
        sent = self.model_dump(include=self.model_fields_set - {"campaign_id"})
        if "campaign_arms" in sent:
            sent["arms"] = sent.pop("campaign_arms")
        return CampaignChanges.model_validate(sent)

    @model_validator(mode="after")
    def _a_change_is_given_once(self) -> CampaignUpdateParams:
        """Refuse an update the operation refuses on its arguments alone: nothing to change, or two changes that
        exclude each other (``short_names`` beside ``aspects``, ``arm_short_names`` beside ``campaign_arms``).

        :raises RefusedInput: Naming which.
        """
        refused_as_input(
            lambda: refuse_an_unsayable_change(self.changes()),
            parameters=tuple(name for name in type(self).model_fields if name not in ("campaign_id", "exploratory")),
        )
        return self


class CampaignRunsParams(EvalBaseModel):
    """``campaign_runs_add`` and ``campaign_runs_remove``."""

    campaign_id: CampaignId
    run_ids: RunIds
    aspect: Annotated[str | None, Field(min_length=1, description=MEMBERSHIP_ASPECT_DESCRIPTION)] = None


#: An arm of a campaign a decision is about, as ``campaign_record`` and ``campaign_disposition`` both name it: one
#: name, one meaning across the tool.
CampaignArmName = Annotated[
    str,
    Field(
        min_length=1,
        description="The arm decided about, by the label the campaign's page shows it under or by its variant key.",
    ),
]


#: Who made a decision on a campaign (a call, or an arm's disposition), as both actions name it.
DecisionMaker = Annotated[
    Literal["person", "model"] | None,
    Field(
        description=(
            "Who decided: a person (name them in person; the host must vouch that you relay their decision) or a "
            "model (name it in call_model). Omitted records neither, and the decision never reads as a person's."
        )
    ),
]

#: The model that made a decision on a campaign, as both actions name it.
DecisionModel = Annotated[
    str | None, Field(min_length=1, description="The model that decided, by id; a model's decision only.")
]

#: The parameters that say who made a decision on a campaign, as both actions name them.
_DECIDER_PARAMETERS = ("made_by", "person", "call_model", "on_behalf_of")

#: Whom a model made a decision on a campaign for, as both actions name it.
DecidedFor = Annotated[
    str | None, Field(min_length=1, description="Who the model decided for; a model's decision only.")
]


#: An overridden bar as a call names it: ``<aspect>/<measure>``, the aspect's label holding no slash. A pattern, so
#: ``campaign_record``'s parameter states it in its schema too.
_OVERRIDDEN_BAR = re.compile(r"[^/]+/[\s\S]+")


class CampaignRecordParams(EvalBaseModel):
    """``campaign_record``."""

    campaign_id: CampaignId
    arm: CampaignArmName
    call_reason: Annotated[str, Field(description="Why the call was made, in the decider's words.")] = ""
    floors_overridden: Annotated[
        list[str],
        Field(description="The key of each broken floor of the decided arm the call overrides, as the page names it."),
    ] = []
    bars_overridden: Annotated[
        list[Annotated[str, Field(json_schema_extra={"pattern": f"^{_OVERRIDDEN_BAR.pattern}$"})]],
        Field(
            description=(
                "Each absolute bar the decided arm missed that the call overrides, as `<aspect>/<measure>` (an aspect "
                "label holds no slash), the aspect and measure the page's bars table names it by."
            )
        ),
    ] = []
    # The analysis whose report the call was made over; omitted for a call on code's readings alone. One name, one
    # meaning across the tool: described as every other action's analysis_id is.
    analysis_id: Annotated[
        str | None, Field(min_length=1, description="A stored analysis's id, as analyses_list names it.")
    ] = None
    made_by: DecisionMaker = None
    person: Annotated[str | None, Field(min_length=1, description=PERSON_DESCRIPTION)] = None
    call_model: DecisionModel = None
    on_behalf_of: DecidedFor = None

    def bars(self) -> list[OverriddenBar]:
        """Each overridden bar, read off its ``<aspect>/<measure>``.

        :return: The bars, in the order named.
        :raises RefusedInput: One is not of that form; never for parameters that validated, whose validator reads
            them.
        """
        bars = []
        for named in self.bars_overridden:
            if not _OVERRIDDEN_BAR.fullmatch(named):
                raise RefusedInput(
                    f"bars_overridden names {named!r}, which is not `<aspect>/<measure>`",
                    remedy="name each overridden bar by its aspect's label and its measure, joined by one slash",
                    parameters=("bars_overridden",),
                )
            aspect, _slash, measure = named.partition("/")
            bars.append(OverriddenBar(aspect=aspect, measure=measure))
        return bars

    @model_validator(mode="after")
    def _each_bar_names_its_aspect_and_measure(self) -> CampaignRecordParams:
        """Refuse an overridden bar that is not ``<aspect>/<measure>``.

        :raises RefusedInput: Naming it.
        """
        self.bars()
        return self

    @model_validator(mode="after")
    def _the_decider_named_as_said(self) -> CampaignRecordParams:
        """Refuse a call naming someone it does not say made it, as the operation does.

        :raises RefusedInput: ``person`` exactly when ``made_by`` is not ``person``; ``call_model`` exactly when it is
            not ``model``; or ``on_behalf_of`` on what no model made.
        """
        refused_as_input(
            lambda: refuse_a_misnamed_decider(
                self.made_by, self.person, self.call_model, self.on_behalf_of, what="call"
            ),
            parameters=_DECIDER_PARAMETERS,
        )
        return self


class CampaignDispositionParams(EvalBaseModel):
    """``campaign_disposition``."""

    campaign_id: CampaignId
    arm: CampaignArmName
    disposition: Annotated[
        Disposition,
        Field(
            description=(
                "What was decided: advanced (it goes on), not_advanced (no further spend; its readings stay), or "
                "stopped (halted). An arm adopted is the campaign's call (campaign_record)."
            )
        ),
    ]
    disposition_reason: Annotated[
        str,
        Field(
            min_length=1,
            description="Why the arm was decided so, in the decider's words, with the figure it was decided on.",
        ),
    ]
    # The analysis whose report the decision was made over; omitted for one on code's readings alone. One name, one
    # meaning across the tool: described as every other action's analysis_id is.
    analysis_id: Annotated[
        str | None, Field(min_length=1, description="A stored analysis's id, as analyses_list names it.")
    ] = None
    made_by: DecisionMaker = None
    person: Annotated[str | None, Field(min_length=1, description=PERSON_DESCRIPTION)] = None
    call_model: DecisionModel = None
    on_behalf_of: DecidedFor = None

    @model_validator(mode="after")
    def _the_decider_named_as_said(self) -> CampaignDispositionParams:
        """Refuse a disposition naming someone it does not say made it, as the operation does.

        :raises RefusedInput: ``person`` exactly when ``made_by`` is not ``person``; ``call_model`` exactly when it is
            not ``model``; or ``on_behalf_of`` on what no model made.
        """
        refused_as_input(
            lambda: refuse_a_misnamed_decider(
                self.made_by, self.person, self.call_model, self.on_behalf_of, what="disposition"
            ),
            parameters=_DECIDER_PARAMETERS,
        )
        return self


class JudgeConfigsListParams(EvalBaseModel):
    """``judge_configs_list``."""

    dim_filter: Annotated[
        str | None, Field(min_length=1, description="List only the configs asking for this dimension.")
    ] = None


class CampaignArchiveParams(EvalBaseModel):
    """``campaign_archive``."""

    campaign_id: CampaignId
    archived: Archived = True


class CampaignParams(EvalBaseModel):
    """An action over one campaign."""

    campaign_id: CampaignId


class AnalysesListParams(CampaignParams):
    """``analyses_list``."""

    cursor: PageCursor = None
    limit: Limit = LIST_PAGE_SIZE


class BarsProposeParams(EvalBaseModel):
    """``bars_propose``: one baseline, a campaign or a schedule's window."""

    campaign_id: CampaignId | None = Field(
        default=None, description="The baseline campaign, as campaigns_list names it; or name schedule instead."
    )
    schedule: str | None = Field(
        default=None,
        min_length=1,
        description="A schedule whose latest window of completed runs is the baseline, by its name; or name "
        "campaign_id instead. Name exactly one of the two.",
    )

    @model_validator(mode="after")
    def _one_baseline(self) -> BarsProposeParams:
        """Refuse a proposal naming neither baseline, or both, as the operation does.

        :raises RefusedInput: Neither or both of ``campaign_id`` and ``schedule``.
        """
        refused_as_input(
            lambda: refuse_a_baseline_not_named_once(self.campaign_id, self.schedule),
            parameters=("campaign_id", "schedule"),
        )
        return self


class AnalysisArchiveParams(EvalBaseModel):
    """``analysis_archive``."""

    analysis_id: AnalysisId
    archived: Archived
    archive_reason: ArchiveReason = None


class AnalysisGenerateParams(EvalBaseModel):
    """``analysis_generate`` and ``analysis_estimate``."""

    campaign_id: CampaignId
    model: WriterModel = None


class ReportReadParams(EvalBaseModel):
    """``report_read``."""

    campaign_id: CampaignId
    format: Format = "markdown"
    trials: Trials = "table"
    static: Static = False
    report_doc_id: str | None = Field(
        default=None,
        min_length=1,
        description=(
            "A stored report document of the campaign, any version (analyses_list names each analysis's "
            "report_doc_id): given, the report is that document's page in place of the campaign's report; omitted, "
            "the campaign's report."
        ),
    )
    include_sessions: bool = Field(
        default=False,
        description=(
            "With json, add the full transcripts of the report document the page draws, as report_doc.sessions: "
            "every session that wrote it, by name. Refused with markdown or html, which never hold a transcript."
        ),
    )

    @model_validator(mode="after")
    def _sessions_only_in_json(self) -> ReportReadParams:
        """Refuse transcripts asked of a page, as the operation does.

        :raises RefusedInput: ``include_sessions`` with a format other than ``json``.
        """
        refused_as_input(
            lambda: refuse_sessions_on_a_page(self.format, self.include_sessions),
            parameters=("include_sessions", "format"),
        )
        return self


class AnalystGapsListParams(EvalBaseModel):
    """``analyst_gaps_list``."""

    since: AwareDatetime | None = Field(
        default=None,
        description=(
            "Read only the gaps stored at or after this time, ISO 8601 with its offset (2026-10-28T00:00:00Z), each "
            "by its own time; omit for every gap."
        ),
    )


class JudgeTemplateCreateParams(JudgeTemplateCreate):
    """``judge_template_create`` — the operation's own arguments, declared once on :class:`~threetears.evals.ops.JudgeTemplateCreate`."""


class JudgeCasesFreezeParams(JudgeCasesFreeze):
    """``judge_cases_freeze`` — the freeze's own arguments, declared once on :class:`~threetears.evals.ops.JudgeCasesFreeze`."""


class JudgeCaseAuthorParams(JudgeCaseAuthor):
    """``judge_case_author`` — the authoring's own arguments, declared once on :class:`~threetears.evals.ops.JudgeCaseAuthor`."""


class JudgeCasesListParams(EvalBaseModel):
    """``judge_cases_list``."""

    template_id: TemplateId


class CasesRenameParams(EvalBaseModel):
    """``cases_rename``."""

    test_case_id: str = Field(
        min_length=1, description="A test case's id, as judge_cases_list or results_list names it."
    )
    case_name: str = Field(
        min_length=1,
        description=(
            "A case's name, as the report should call it: one token such as double-charge, not a bare number or a "
            "generated id, and used by no other case of its template or of a case set listing it."
        ),
    )


class JudgeProfilesRecordParams(JudgeProfilesRecord):
    """``judge_profiles_record`` — the recording's own arguments, declared once on :class:`~threetears.evals.ops.JudgeProfilesRecord`."""


class JudgeProfilesListParams(EvalBaseModel):
    """``judge_profiles_list``."""

    criterion_dim: str | None = Field(
        default=None, min_length=1, description="Only the profiles of this criterion's dim; omitted lists every one."
    )


class WriterTemplateCreateParams(WriterTemplateCreate):
    """``writer_template_create`` — the operation's own arguments, declared once on
    :class:`~threetears.evals.ops.report_writer.writer_bank.WriterTemplateCreate`."""


def _described(parameter: Any) -> str | None:
    """The description an annotated parameter type declares."""
    return next((meta.description for meta in get_args(parameter)[1:] if isinstance(meta, FieldInfo)), None)


_MINT = WriterCaseMint.model_fields
_SPLIT = WriterSplit.model_fields


class WriterCaseMintParams(EvalBaseModel):
    """``writer_case_mint`` — the mint's arguments, flat: a tool's parameters hold no nested model, so the split's
    three fields are parameters of their own, each described as :class:`WriterSplit` describes it."""

    template_id: TemplateId
    # Nullable here, so each takes its shared parameter's description: one name, one meaning on a tool.
    campaign_id: str | None = Field(default=None, min_length=1, description=_described(CampaignId))
    analysis_id: str | None = Field(default=None, min_length=1, description=_described(AnalysisId))
    snapshot_id: str | None = Field(default=None, min_length=1, description=_MINT["snapshot_id"].description)
    withhold: list[str] = Field(default_factory=list, description=_MINT["withhold"].description)
    skill: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", description=_MINT["skill"].description)
    group: str | None = Field(default=None, min_length=1, description=_MINT["group"].description)
    stratum: str | None = Field(default=None, min_length=1, description=_MINT["stratum"].description)
    dev_set: str = Field(default=_SPLIT["dev"].default, min_length=1, description=_SPLIT["dev"].description)
    held_out_set: str = Field(
        default=_SPLIT["held_out"].default, min_length=1, description=_SPLIT["held_out"].description
    )
    held_out_fraction: float = Field(
        default=_SPLIT["held_out_fraction"].default, gt=0, lt=1, description=_SPLIT["held_out_fraction"].description
    )

    @model_validator(mode="after")
    def _a_mint_the_operation_takes(self) -> WriterCaseMintParams:
        """Refuse what the operation's arguments refuse: no source or several, or one name for both sets.

        :raises RefusedInput: Naming which.
        """
        try:
            self.mint()
        except ValidationError as invalid:
            raise RefusedInput(
                "; ".join(str(error["msg"]).removeprefix("Value error, ") for error in invalid.errors()),
                remedy="name exactly one of campaign_id, analysis_id and snapshot_id, and two different set names",
                parameters=("campaign_id", "analysis_id", "snapshot_id", "dev_set", "held_out_set"),
            ) from invalid
        return self

    def mint(self) -> WriterCaseMint:
        """The operation's arguments.

        :return: The mint.
        :raises ValidationError: No source or several are named, or one name is given for both sets; never for
            parameters that validated, whose validator builds it.
        """
        return WriterCaseMint(
            template_id=self.template_id,
            campaign_id=self.campaign_id,
            analysis_id=self.analysis_id,
            snapshot_id=self.snapshot_id,
            withhold=self.withhold,
            skill=self.skill,
            group=self.group,
            stratum=self.stratum,
            split=WriterSplit(dev=self.dev_set, held_out=self.held_out_set, held_out_fraction=self.held_out_fraction),
        )


class WriterCaseArchiveParams(EvalBaseModel):
    """``writer_case_archive``."""

    writer_case_id: WriterCaseId
    archived: Archived = True
    archive_reason: ArchiveReason = None


class WriterPromotionParams(EvalBaseModel):
    """``writer_promotion``."""

    campaign_id: CampaignId
    candidate: str = Field(
        min_length=1, description="The candidate arm, by its label or its variant key; never the control."
    )
    pairwise_job: JobId | None = Field(
        default=None,
        description="The completed writer_pairwise job over this candidate, whose report is the primary reading; "
        "without one the read never promotes.",
    )


class WriterPairwiseParams(EvalBaseModel):
    """``writer_pairwise``."""

    campaign_id: CampaignId
    candidate: str = Field(
        min_length=1, description="The candidate arm, by its label or its variant key; never the control."
    )


class ScopePivotParams(EvalBaseModel):
    """``scope_pivot``."""

    row_factor: RowFactor
    column_factor: ColumnFactor
    metric: Metric = None
    weighting: Weighting = None
    subject_filter: SubjectFilter = None
    run_status: RunStatusFilter = "completed"
    predicted_cost: PredictedCost = None
    launched_run_ids: Annotated[
        list[str] | None,
        Field(
            description="The runs the estimated launch made (the run ids its launch job names, as run_ids), with predicted_cost: each "
            "predicted cell then says how many of its observations came from other runs."
        ),
    ] = None

    @model_validator(mode="after")
    def _an_estimate_the_pivot_reads(self) -> ScopePivotParams:
        """Refuse a predicted_cost that is neither estimate, as the pivot does.

        :raises RefusedInput: It reads as neither a launch estimate nor a cost estimate.
        """
        if self.predicted_cost is not None:
            predicted = self.predicted_cost
            refused_as_input(lambda: read_predicted_cost(predicted), parameters=("predicted_cost",))
        return self

    @model_validator(mode="after")
    def _launched_runs_beside_their_estimate(self) -> ScopePivotParams:
        """Refuse launched runs named with no estimate to set them against, as the operation does.

        :raises RefusedInput: ``launched_run_ids`` names runs without ``predicted_cost``.
        """
        refused_as_input(
            lambda: refuse_launched_runs_without_an_estimate(self.predicted_cost, self.launched_run_ids),
            parameters=("launched_run_ids", "predicted_cost"),
        )
        return self


class RunsCompareParams(EvalBaseModel):
    """``runs_compare``."""

    baseline_run_id: Annotated[
        str, Field(min_length=1, description="The run read as the baseline (A), as runs_list names it.")
    ]
    candidate_run_id: Annotated[
        str, Field(min_length=1, description="The run read against the baseline (B), as runs_list names it.")
    ]


class RunsBisectParams(RunsCompareParams):
    """``runs_bisect``: the same two runs ``runs_compare`` takes."""


class ScopeHistoryParams(EvalBaseModel):
    """``scope_history``."""

    metric: Metric = None
    min_absolute_change: MinAbsoluteChange = 0.0
    min_relative_change: MinRelativeChange = 0.0
    subject_filter: SubjectFilter = None
    run_status: RunStatusFilter = "completed"


class ScopeFrontierParams(EvalBaseModel):
    """``scope_frontier``."""

    bar: Annotated[
        float | None,
        Field(
            ge=0.0,
            le=1.0,
            description="The pass^k a variant must clear, from 0 to 1; omitted ranks the variants without a verdict.",
        ),
    ] = None
    subject_filter: SubjectFilter = None
    run_status: RunStatusFilter = "completed"


class ScopeExportParams(EvalBaseModel):
    """``scope_export``."""

    export_format: ExportFormat = "csv"
    run_status: RunStatusFilter = "completed"
    export_run_ids: ExportRunIds = None
    export_after_run_id: ExportAfterRunId = None
    export_after_case_id: ExportAfterCaseId = None

    @model_validator(mode="after")
    def _a_start_a_page_has(self) -> ScopeExportParams:
        """Refuse a page start no page of the export has, as the operation does.

        :raises RefusedInput: ``export_after_case_id`` without ``export_after_run_id``; or ``export_after_run_id``
            outside ``export_run_ids``.
        """
        refused_as_input(
            lambda: refuse_an_export_start_no_page_has(
                self.export_run_ids, self.export_after_run_id, self.export_after_case_id
            ),
            parameters=("export_after_case_id", "export_after_run_id", "export_run_ids"),
        )
        return self


class CampaignExportParams(EvalBaseModel):
    """``campaign_export``."""

    campaign_id: CampaignId
    built_by: Annotated[
        Annotated[str, Field(min_length=1, json_schema_extra={"pattern": f"^{BUILT_BY_FORM.pattern}$"})] | None,
        Field(
            description="Provenance: the module:callable this host's profile comes from, recorded in the profile as "
            "built_by. The mint never imports it; its operator names the factory (--host). Omitted, the profile names "
            "none.",
        ),
    ] = None
    export_after_doc_type: Annotated[
        str | None,
        Field(min_length=1, description="The previous page's next_after_doc_type; omitted for the first page."),
    ] = None
    export_after_document_id: Annotated[
        str | None,
        Field(
            min_length=1,
            description="The previous page's next_after_document_id, named with export_after_doc_type.",
        ),
    ] = None

    @model_validator(mode="after")
    def _built_by_names_a_factory(self) -> CampaignExportParams:
        """Refuse a built_by that names no factory, as the export does.

        :raises RefusedInput: It is not ``module:callable``.
        """
        refused_as_input(lambda: checked_built_by(self.built_by), parameters=("built_by",))
        return self

    @model_validator(mode="after")
    def _a_whole_cursor(self) -> CampaignExportParams:
        """Refuse a cursor the paged export would misread (half of one, or a type the engine stores none of), as the
        operation does.

        :raises RefusedInput: Naming which.
        """
        refused_as_input(
            lambda: refuse_an_unreadable_cursor(True, self.export_after_doc_type, self.export_after_document_id),
            parameters=("export_after_doc_type", "export_after_document_id"),
        )
        return self


class LaunchEstimateParams(RunLaunchParams):
    """``launch_estimate`` — what a ``run_launch`` with the same arguments would cost, priced by its own rule."""

    n_test_cases: CaseCount = None


class ScopeOutOfRunSpendParams(EvalBaseModel):
    """``scope_out_of_run_spend`` — what the engine spent outside any run, narrowed or not."""

    purpose_filter: Annotated[
        KnownOutOfRunPurpose | None,
        Field(
            description="Only calls made for this purpose: variation (a launch's case generation), proposer (a "
            "rubric draft), analysis (an analysis generation), judge (a judge's repeat or temperature comparison) "
            "or second_judge (a second judge's pass)."
        ),
    ] = None
    launch_group_filter: Annotated[
        str | None,
        Field(min_length=1, description="Only the calls one launch's case generation made; its runs carry this id."),
    ] = None
    template_filter: Annotated[
        str | None, Field(min_length=1, description="Only calls made for this template, by id.")
    ] = None


class ResultRateParams(EvalBaseModel):
    """``result_rate``."""

    result_id: ResultId
    rubric_dim: Annotated[
        str, Field(min_length=1, description="The judged dimension rated, spelled as the result's score spells it.")
    ]
    score: Annotated[int, Field(description="The score, on the dimension's scale: 1-5, or 1 (pass) / 0 (fail).")]
    rating_reason: Annotated[str, Field(min_length=1, description="Why that score, in the rater's own words.")]


class ResultRatePersonParams(ResultRateParams):
    """``result_rate_person``."""

    person: Annotated[str, Field(min_length=1, description=PERSON_DESCRIPTION)]
    rating_source: Annotated[
        str, Field(min_length=1, description="Where the person gave the rating, e.g. a blind read's id.")
    ]
    rated_at: Annotated[
        str | None,
        Field(
            min_length=1,
            description=(
                "When the person gave the rating, ISO-8601 with an offset, not in the future; omitted is now and "
                "replaces their stored rating of the same thing. Dated, it replaces one given at the same time or "
                "earlier; one they gave later stands, and this call is refused (conflict, 409)."
            ),
        ),
    ] = None


class ResultRegradeParams(EvalBaseModel):
    """``result_regrade``."""

    result_id: ResultId
    checks: Annotated[bool, Field(description="Re-grade the result's check dims (goal checks) from its trace.")] = True
    judges: Annotated[
        bool,
        Field(
            description="Name its judged dims whose judging failed and the claim criteria it lost; this action never "
            "asks a judge."
        ),
    ] = True
    apply: Annotated[
        bool,
        Field(
            description="Store the re-graded check verdicts, and settle claim criteria still pending from their stored "
            "grade at no cost; false (the default) reports and writes nothing. A result with judged dims whose judging "
            "failed or claim criteria it lost is refused, since grading them again spends and this action makes no "
            "model call: apply with judges=false to store the checks alone."
        ),
    ] = False
    claims_definition: Annotated[
        ClaimsDefinition,
        Field(
            description="Which definition its claim criteria are graded again under: `recorded` (the default), the one "
            "the cell recorded, naming only the criteria it lost; or `current`, today's, naming every criterion "
            "graded under another definition than today's, completed or lost, with its recorded and today's "
            "fingerprints and its price ceiling (claims_redefined, claim_ceiling_usd), and every criterion the cell "
            "lost under today's definition, with what it lost and the loss (claims_lost), graded again under the same "
            "definition; each with its web step priced on the web checks the cell stored, since it searches nothing. "
            "`current` reads the criterion from the run's own template revision, so a change that landed as a later "
            "revision is never applied. "
            "Reading today's fingerprints and prices makes no model "
            "call; grading them again spends, and is applied through result_regrade_claims under a "
            "max_regrade_cost_usd cap."
        ),
    ] = "recorded"


class ResultRegradeClaimsParams(EvalBaseModel):
    """``result_regrade_claims``."""

    result_id: ResultId
    max_regrade_cost_usd: Annotated[
        float,
        Field(
            gt=0,
            allow_inf_nan=False,
            description="The cap: the most grading the result's claim criteria again may spend, in dollars. Refused, "
            "with nothing spent, when their price ceilings together (result_regrade with claims_definition=current "
            "reports them as claim_ceiling_usd) pass it or one cannot be priced; each criterion is held to its own "
            "ceiling while it is graded. At or below the host's run cost ceiling, as a launch's max_cost_usd is.",
        ),
    ]


class RunRemeasureParams(EvalBaseModel):
    """``run_remeasure``."""

    run_id: RunId
    store: Annotated[
        bool,
        Field(
            description="Store the values read again and mark the run; false (the default) reports and writes nothing."
        ),
    ] = False


#: The parameter each attestable coordinate is stated in: one entry per value of AttestableCoordinate.
_ATTESTED_IN: dict[AttestableCoordinate, str] = {
    "measure_definition": "measure_definitions",
    "served_model": "served_model",
}


class RunsAttestParams(EvalBaseModel):
    """``runs_attest``."""

    run_ids: RunIds
    coordinate: Annotated[
        AttestableCoordinate,
        Field(
            description="Which coordinate of the runs' identity is stated: measure_definition (what each host "
            "measure counted when the runs' values were read) or served_model (the model that answered their "
            "candidate calls). No other coordinate is stated after the fact."
        ),
    ]
    measure_definitions: Annotated[
        dict[str, str] | None,
        Field(
            description="For measure_definition: measure key -> the definition digest those runs ran under, as the "
            "host computes it from the measure descriptors as they were. Omitted: the host's current definitions, "
            "for runs made since its last definition change."
        ),
    ] = None
    served_model: Annotated[
        str | None,
        Field(
            min_length=1,
            description="For served_model: the model that answered those runs' candidate calls, as a provider's "
            "response would name it: the dated version, never a floating alias.",
        ),
    ] = None
    attestation_note: Annotated[
        str | None, Field(description="Why the host knows what it states of the runs, in its own words.")
    ] = None

    @model_validator(mode="after")
    def _the_coordinate_stated_in_its_own_parameter(self) -> RunsAttestParams:
        """Refuse a statement of one coordinate in another's parameter, and one of the served model that names none.

        :raises RefusedInput: ``measure_definitions`` beside ``served_model``'s coordinate, or ``served_model``
            beside ``measure_definition``'s; or the ``served_model`` coordinate without ``served_model``.
        """
        if misplaced := sorted(
            name
            for coordinate, name in _ATTESTED_IN.items()
            if coordinate != self.coordinate and getattr(self, name) is not None
        ):
            raise RefusedInput(
                f"{', '.join(misplaced)} states another coordinate than {self.coordinate}",
                remedy=f"pass {_ATTESTED_IN[self.coordinate]} alone, or attest the other coordinate in a call of its own",
                parameters=(*misplaced, "coordinate"),
            )
        if self.coordinate == "served_model" and self.served_model is None:
            raise RefusedInput(
                "a statement of the served model names the model",
                remedy="pass served_model",
                parameters=("served_model",),
            )
        return self


SecondJudgeModel = Annotated[
    str, Field(min_length=1, description="The model the second judge sends every judged dimension to.")
]
SecondJudgeConfigIds = Annotated[
    dict[str, str] | None,
    Field(
        description="dim -> the versioned judge config whose prompt asks the second judge for that dim, each dim "
        "named <context>.<dim> as the run's scores spell it; omitted for the prompts the run recorded. A dim absent "
        "from a map given is asked with the built-in prompt."
    ),
]
SecondJudgeTemperature = Annotated[
    float | None,
    Field(
        ge=0.0,
        le=2.0,
        description="The temperature every second-judge call is requested at; omitted for what each prompt asks.",
    ),
]
ResultIds = Annotated[
    list[str] | None,
    Field(description="A run's result ids, as results_list names them; omitted for every result of the run."),
]


class JudgeRepeatParams(EvalBaseModel):
    """``judge_repeat``, ``judge_repeat_estimate`` and ``judge_repeat_agreement``."""

    run_id: RunId
    result_ids: ResultIds = None


class JudgeDriftParams(EvalBaseModel):
    """``judge_drift_check``."""

    run_id: RunId
    second_judge_model: SecondJudgeModel
    second_judge_config_ids: SecondJudgeConfigIds = None
    second_judge_temperature: SecondJudgeTemperature = None
    result_ids: ResultIds = None

    def judge(self) -> SecondJudge:
        """The second judge these parameters name.

        :raises RefusedInput: The judge does not validate — a dimension in ``second_judge_config_ids`` not named as
            ``<context>.<dim>`` (:class:`~threetears.evals.schema.models.SecondJudge`), say; never for parameters
            that validated, whose validator builds it.
        """
        try:
            return SecondJudge(
                model=self.second_judge_model,
                config_ids=self.second_judge_config_ids,
                temperature=self.second_judge_temperature,
            )
        except ValidationError as e:
            raise RefusedInput(
                "invalid second judge: " + "; ".join(f"{error['msg']} ({error['loc']})" for error in e.errors()),
                remedy=f"name each dimension as the run's scores spell it ({FIND_JUDGE_CONFIG})",
                parameters=("second_judge_config_ids",),
            ) from e

    @model_validator(mode="after")
    def _a_judge_the_run_reads(self) -> JudgeDriftParams:
        """Refuse a second judge that does not validate, as the judge itself does.

        :raises RefusedInput: Naming why.
        """
        self.judge()
        return self


class JudgeSecondParams(JudgeDriftParams):
    """``judge_second`` and ``judge_second_estimate``."""

    sample_fraction: Annotated[
        float,
        Field(gt=0.0, le=1.0, description="The share of the run's judged results the second judge is asked about."),
    ] = 1.0
    sample_seed: Annotated[
        int, Field(description="The seed the share is drawn with; the same seed draws the same results.")
    ] = 0


class JudgeTemperatureParams(EvalBaseModel):
    """``judge_temperature`` and ``judge_temperature_estimate``."""

    run_id: RunId
    selection: Annotated[
        TemperatureSelection,
        Field(
            description="Which scored dims are re-judged: borderline (stored score inside the scale, or a recorded "
            "repeat or second judge disagreed) or all."
        ),
    ] = "borderline"
    repeats: Annotated[
        int, Field(ge=2, le=50, description="How many times each dim is judged at each temperature.")
    ] = DEFAULT_TEMPERATURE_REPEATS
    result_ids: ResultIds = None


class RunDeleteParams(EvalBaseModel):
    """``run_delete``."""

    run_id: RunId
    confirm: Confirm


class AnalysisDeleteParams(EvalBaseModel):
    """``analysis_delete``."""

    analysis_id: AnalysisId
    confirm: Confirm


class InsightsListParams(EvalBaseModel):
    """``insights_list``."""

    subject_filter: SubjectFilter = None
    campaign_filter: CampaignFilter = None
    cursor: PageCursor = None
    limit: Limit = LIST_PAGE_SIZE


class InsightParams(EvalBaseModel):
    """``insight_get``."""

    insight_id: InsightId


class InsightDeleteParams(EvalBaseModel):
    """``insight_delete``."""

    insight_id: InsightId
    confirm: Confirm


# --- the handlers ------------------------------------------------------------------------------------


async def _templates_list(host: OpsHost, caller: Caller, _: NoParams) -> TemplateListing:
    return await run_blocking(host.eval_host.blocking_executor, templates_list, host.eval_host, caller.scope_id)


async def _runs_unreadable(host: OpsHost, caller: Caller, params: RunsUnreadableParams) -> UnreadableRunsListing:
    eval_host = host.eval_host
    return await run_blocking(eval_host.blocking_executor, runs_unreadable, eval_host, caller.scope_id)


async def _runs_list(host: OpsHost, caller: Caller, params: RunsListParams) -> RunListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        runs_list,
        eval_host,
        caller.scope_id,
        status=params.status,
        include_archived=params.include_archived,
        label=params.label,
        spend_mode=params.spend_mode_filter,
        cursor=params.cursor,
        limit=params.limit,
    )


async def _run_get(host: OpsHost, caller: Caller, params: RunParams) -> EvalSummary:
    return await run_blocking(host.eval_host.blocking_executor, run_get, host.eval_host, params.run_id, caller.scope_id)


async def _results_list(host: OpsHost, caller: Caller, params: ResultsListParams) -> ResultListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            results_list,
            condition=None if params.condition_filter is None else ResultOutcome(params.condition_filter),
            offset=params.offset,
            limit=params.limit,
        ),
        eval_host,
        params.run_id,
        caller.scope_id,
    )


async def _result_get(host: OpsHost, caller: Caller, params: ResultGetParams) -> ResultDetail:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(result_get, part=params.part),
        eval_host,
        params.result_id,
        caller.scope_id,
    )


async def _run_launch(host: OpsHost, caller: Caller, params: RunLaunchParams) -> JobsStarted:
    return await run_launch(host, params, caller.scope_id)


async def _job_poll(host: OpsHost, caller: Caller, params: JobParams) -> JobStatus:
    return await job_poll(host, params.job_id, caller.scope_id)


async def _job_cancel(host: OpsHost, caller: Caller, params: JobCancelParams) -> JobStatus:
    return await job_cancel(host, params.job_id, caller.scope_id, reason=params.reason)


async def _job_resume(host: OpsHost, caller: Caller, params: JobResumeParams) -> JobsStarted:
    return await job_resume(host, params.job_id, caller.scope_id, max_cost_usd=params.max_cost_usd)


async def _jobs_resumable(host: OpsHost, caller: Caller, params: NoParams) -> ResumableJobs:
    eval_host = host.eval_host
    return await run_blocking(eval_host.blocking_executor, resumable_jobs, eval_host.storage, [caller.scope_id])


async def _run_archive(host: OpsHost, caller: Caller, params: RunArchiveParams) -> RunLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor, run_archive, eval_host, params.run_id, caller.scope_id, archived=params.archived
    )


async def _run_label(host: OpsHost, caller: Caller, params: RunLabelParams) -> RunLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor, run_label, eval_host, params.run_id, caller.scope_id, labels=params.run_labels
    )


async def _sweep_launch(host: OpsHost, caller: Caller, params: SweepLaunchParams) -> JobsStarted:
    return await sweep_launch(host, params.arguments(), caller.scope_id, created_by=caller.identity)


async def _case_set_mint(host: OpsHost, caller: Caller, params: CaseSetMintParams) -> CaseSetLine:
    eval_host = host.eval_host
    arguments = CaseSetMint.model_validate(params.model_dump())
    return await run_blocking(eval_host.blocking_executor, case_set_mint, eval_host, arguments, caller.scope_id)


async def _case_sets_list(host: OpsHost, caller: Caller, params: CaseSetsListParams) -> CaseSetListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(case_sets_list, name=params.case_set_filter),
        eval_host,
        caller.scope_id,
    )


async def _campaigns_list(host: OpsHost, caller: Caller, params: CampaignsListParams) -> CampaignListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        campaigns_list,
        eval_host,
        caller.scope_id,
        archived=params.archived(),
        cursor=params.cursor,
        limit=params.limit,
    )


async def _campaign_create(host: OpsHost, caller: Caller, params: CampaignCreateParams) -> CampaignLine:
    eval_host = host.eval_host
    # `campaign_arms` on the tool, since a sweep's `arms` are launch specs: one name, one meaning across a tool.
    fields = params.model_dump()
    fields["arms"] = fields.pop("campaign_arms")
    definition = CampaignDefinition.model_validate(fields)
    return await run_blocking(
        eval_host.blocking_executor,
        campaign_create,
        eval_host,
        definition,
        caller.scope_id,
        created_by=caller.identity,
    )


async def _campaign_update(host: OpsHost, caller: Caller, params: CampaignUpdateParams) -> CampaignLine:
    eval_host = host.eval_host
    # Only what the caller sent: an omitted declared_design leaves the declaration alone, a null one withdraws it.
    # `campaign_arms` on the tool, as campaign_create's, since a sweep's `arms` are launch specs.
    return await run_blocking(
        eval_host.blocking_executor,
        campaign_update,
        eval_host,
        params.campaign_id,
        params.changes(),
        caller.scope_id,
        updated_by=caller.identity,
    )


async def _campaign_runs_add(host: OpsHost, caller: Caller, params: CampaignRunsParams) -> CampaignLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(campaign_runs_add, aspect=params.aspect),
        eval_host,
        params.campaign_id,
        params.run_ids,
        caller.scope_id,
    )


async def _campaign_runs_remove(host: OpsHost, caller: Caller, params: CampaignRunsParams) -> CampaignLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(campaign_runs_remove, aspect=params.aspect),
        eval_host,
        params.campaign_id,
        params.run_ids,
        caller.scope_id,
    )


async def _campaign_record(host: OpsHost, caller: Caller, params: CampaignRecordParams) -> CampaignCallLine:
    eval_host = host.eval_host
    bars = params.bars()
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            campaign_record,
            arm=params.arm,
            called_by=caller.identity,
            reason=params.call_reason,
            floors_overridden=params.floors_overridden,
            bars_overridden=bars,
            analysis_id=params.analysis_id,
            made_by=params.made_by,
            person=params.person,
            model=params.call_model,
            on_behalf_of=params.on_behalf_of,
        ),
        eval_host,
        params.campaign_id,
        caller.scope_id,
    )


async def _campaign_disposition(host: OpsHost, caller: Caller, params: CampaignDispositionParams) -> ArmDispositionLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            campaign_disposition,
            arm=params.arm,
            disposition=params.disposition,
            reason=params.disposition_reason,
            decided_by=caller.identity,
            analysis_id=params.analysis_id,
            made_by=params.made_by,
            person=params.person,
            model=params.call_model,
            on_behalf_of=params.on_behalf_of,
        ),
        eval_host,
        params.campaign_id,
        caller.scope_id,
    )


async def _judge_configs_list(host: OpsHost, caller: Caller, params: JudgeConfigsListParams) -> JudgeConfigListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(judge_configs_list, rubric_dim_id=params.dim_filter),
        eval_host,
        caller.scope_id,
    )


async def _campaign_archive(host: OpsHost, caller: Caller, params: CampaignArchiveParams) -> CampaignLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        campaign_archive,
        eval_host,
        params.campaign_id,
        caller.scope_id,
        archived=params.archived,
    )


async def _analyses_list(host: OpsHost, caller: Caller, params: AnalysesListParams) -> AnalysisListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        analyses_list,
        eval_host,
        params.campaign_id,
        caller.scope_id,
        cursor=params.cursor,
        limit=params.limit,
    )


async def _analyses_undescribable(
    host: OpsHost, caller: Caller, params: AnalysesUndescribableParams
) -> UndescribableArmsListing:
    eval_host = host.eval_host
    return await run_blocking(eval_host.blocking_executor, analyses_undescribable, eval_host, caller.scope_id)


async def _analysis_generate(host: OpsHost, caller: Caller, params: AnalysisGenerateParams) -> JobsStarted:
    return await analysis_generate(
        host, params.campaign_id, caller.scope_id, writer=campaign_report_writer(caller), model=params.model
    )


async def _analysis_estimate(
    host: OpsHost, caller: Caller, params: AnalysisGenerateParams
) -> AnalysisGenerationEstimate:
    return await analysis_estimate(host, params.campaign_id, caller.scope_id, model=params.model)


async def _analysis_archive(host: OpsHost, caller: Caller, params: AnalysisArchiveParams) -> AnalysisLine:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(analysis_archive, archived=params.archived, reason=params.archive_reason),
        eval_host,
        params.analysis_id,
        caller.scope_id,
    )


async def _report_read(host: OpsHost, caller: Caller, params: ReportReadParams) -> ReportDocument:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        report_read,
        eval_host,
        params.campaign_id,
        caller.scope_id,
        format=params.format,
        trials=params.trials,
        static=params.static,
        report_doc_id=params.report_doc_id,
        include_sessions=params.include_sessions,
    )


async def _analyst_gaps_list(host: OpsHost, caller: Caller, params: AnalystGapsListParams) -> GapDigest:
    since: datetime | None = params.since
    return await analyst_gaps_list(host, caller.scope_id, since=since)


async def _bars_propose(host: OpsHost, caller: Caller, params: BarsProposeParams) -> BarProposals:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(bars_propose, schedule=params.schedule),
        eval_host,
        params.campaign_id,
        caller.scope_id,
    )


async def _judge_template_create(host: OpsHost, caller: Caller, params: JudgeTemplateCreateParams) -> TemplateLine:
    create = JudgeTemplateCreate.model_validate(params.model_dump())
    return await run_blocking(host.eval_host.blocking_executor, judge_template_create, host, create, caller.scope_id)


async def _judge_cases_freeze(host: OpsHost, caller: Caller, params: JudgeCasesFreezeParams) -> JudgeCaseFreezeReport:
    eval_host = host.eval_host
    freeze = JudgeCasesFreeze.model_validate(params.model_dump())
    return await run_blocking(eval_host.blocking_executor, judge_cases_freeze, eval_host, freeze, caller.scope_id)


async def _judge_cases_list(host: OpsHost, caller: Caller, params: JudgeCasesListParams) -> JudgeCaseListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor, judge_cases_list, eval_host, params.template_id, caller.scope_id
    )


async def _cases_rename(host: OpsHost, caller: Caller, params: CasesRenameParams) -> CaseRenamed:
    eval_host = host.eval_host
    corpus = None if host.seed_corpus is None else host.seed_corpus(caller.scope_id)
    return await run_blocking(
        eval_host.blocking_executor,
        partial(case_rename, corpus=corpus),
        eval_host,
        caller.scope_id,
        params.test_case_id,
        params.case_name,
    )


async def _judge_case_author(host: OpsHost, caller: Caller, params: JudgeCaseAuthorParams) -> JudgeCaseFreezeReport:
    eval_host = host.eval_host
    case = JudgeCaseAuthor.model_validate(params.model_dump())
    # The caller relays the case, authoring it as itself or for the person it names; the host attests which.
    return await run_blocking(
        eval_host.blocking_executor,
        partial(judge_case_author, collected_by=caller.identity),
        eval_host,
        case,
        caller.scope_id,
    )


async def _judge_profiles_record(
    host: OpsHost, caller: Caller, params: JudgeProfilesRecordParams
) -> JudgeProfileRecording:
    eval_host = host.eval_host
    record = JudgeProfilesRecord.model_validate(params.model_dump())
    return await run_blocking(eval_host.blocking_executor, judge_profiles_record, eval_host, record, caller.scope_id)


async def _judge_profiles_list(host: OpsHost, caller: Caller, params: JudgeProfilesListParams) -> JudgeProfileListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(judge_profiles_list, rubric_dim=params.criterion_dim),
        eval_host,
        caller.scope_id,
    )


async def _writer_template_create(host: OpsHost, caller: Caller, params: WriterTemplateCreateParams) -> TemplateLine:
    create = WriterTemplateCreate.model_validate(params.model_dump())
    return await run_blocking(host.eval_host.blocking_executor, writer_template_create, host, create, caller.scope_id)


async def _writer_case_mint(host: OpsHost, caller: Caller, params: WriterCaseMintParams) -> MintedWriterCase:
    return await writer_case_mint(host, params.mint(), caller.scope_id, created_by=caller.identity)


async def _writer_case_archive(host: OpsHost, caller: Caller, params: WriterCaseArchiveParams) -> WriterCaseState:
    stored = await writer_case_archive(
        host, params.writer_case_id, caller.scope_id, archived=params.archived, reason=params.archive_reason
    )
    return WriterCaseState.of(stored)


async def _writer_promotion(host: OpsHost, caller: Caller, params: WriterPromotionParams) -> WriterPromotion:
    eval_host = host.eval_host
    pairwise = None if params.pairwise_job is None else await job_poll(host, params.pairwise_job, caller.scope_id)
    return await run_blocking(
        eval_host.blocking_executor,
        partial(writer_promotion, candidate=params.candidate, pairwise_job=pairwise),
        eval_host,
        params.campaign_id,
        caller.scope_id,
    )


async def _writer_pairwise(host: OpsHost, caller: Caller, params: WriterPairwiseParams) -> JobsStarted:
    return await writer_pairwise(host, params.campaign_id, caller.scope_id, candidate=params.candidate)


async def _scope_pivot(host: OpsHost, caller: Caller, params: ScopePivotParams) -> PivotTable:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        scope_pivot,
        eval_host,
        caller.scope_id,
        row_factor=params.row_factor,
        column_factor=params.column_factor,
        metric=params.metric,
        weighting=params.weighting,
        subject_id=params.subject_filter,
        status=params.run_status,
        predicted_cost=params.predicted_cost,
        launched_run_ids=params.launched_run_ids or (),
    )


async def _runs_compare(host: OpsHost, caller: Caller, params: RunsCompareParams) -> RunsCompared:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        runs_compare,
        eval_host,
        params.baseline_run_id,
        params.candidate_run_id,
        caller.scope_id,
    )


async def _runs_bisect(host: OpsHost, caller: Caller, params: RunsBisectParams) -> RunsBisected:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        runs_bisect,
        eval_host,
        params.baseline_run_id,
        params.candidate_run_id,
        caller.scope_id,
    )


async def _scope_history(host: OpsHost, caller: Caller, params: ScopeHistoryParams) -> HistoryResult:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        scope_history,
        eval_host,
        caller.scope_id,
        metric=params.metric,
        min_absolute_change=params.min_absolute_change,
        min_relative_change=params.min_relative_change,
        subject_id=params.subject_filter,
        status=params.run_status,
    )


async def _scope_frontier(host: OpsHost, caller: Caller, params: ScopeFrontierParams) -> FrontierResult:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        scope_frontier,
        eval_host,
        caller.scope_id,
        bar=params.bar,
        subject_id=params.subject_filter,
        status=params.run_status,
    )


async def _scope_export(host: OpsHost, caller: Caller, params: ScopeExportParams) -> ScoreExport:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        scope_export,
        eval_host,
        caller.scope_id,
        format=params.export_format,
        status=params.run_status,
        run_ids=params.export_run_ids,
        after_run_id=params.export_after_run_id,
        after_case_id=params.export_after_case_id,
    )


async def _campaign_export(host: OpsHost, caller: Caller, params: CampaignExportParams) -> CampaignExport:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            campaign_export,
            eval_host,
            caller.scope_id,
            params.campaign_id,
            built_by=params.built_by,
            paged=True,
            after_doc_type=params.export_after_doc_type,
            after_document_id=params.export_after_document_id,
            max_bytes=host.campaign_export_max_bytes,
        ),
    )


async def _scope_out_of_run_spend(
    host: OpsHost, caller: Caller, params: ScopeOutOfRunSpendParams
) -> OutOfRunSpendReport:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            scope_out_of_run_spend,
            eval_host,
            caller.scope_id,
            purpose=params.purpose_filter,
            launch_group_id=params.launch_group_filter,
            template_id=params.template_filter,
        ),
    )


async def _launch_estimate(host: OpsHost, caller: Caller, params: LaunchEstimateParams) -> LaunchEstimate:
    return await launch_estimate(
        host,
        LaunchArguments.model_validate(params.model_dump(exclude={"n_test_cases"})),
        caller.scope_id,
        n_test_cases=params.n_test_cases,
    )


async def _result_regrade(host: OpsHost, caller: Caller, params: ResultRegradeParams) -> Regrade:
    eval_host = host.eval_host
    checks, judges, definition = params.checks, params.judges, params.claims_definition
    reported = await regrade(
        eval_host,
        params.result_id,
        caller.scope_id,
        checks=checks,
        judges=judges,
        apply=False,
        claims_definition=definition,
    )
    if not params.apply:
        return reported
    if reported.judge_dims or reported.claim_criteria:
        asked = ", ".join([*reported.judge_dims, *reported.claim_criteria])
        raise ValidationFailedError(
            f"result '{params.result_id}' has judged dims or claim criteria to grade again ({asked}); "
            "asking its judge again spends, and this action makes no model call",
            remedy="apply with judges=false to store the re-graded checks; grade the claim criteria again under "
            "today's definition through result_regrade_claims with a max_regrade_cost_usd cap; the host asks the judged dims "
            "and lost claim criteria again through regrade(..., apply=True), with its web search for a criterion that "
            "searches",
        )
    return await regrade(
        eval_host,
        params.result_id,
        caller.scope_id,
        checks=checks,
        judges=judges,
        apply=True,
        claims_definition=definition,
    )


async def _result_regrade_claims(host: OpsHost, caller: Caller, params: ResultRegradeClaimsParams) -> JobsStarted:
    """Admit grading one stored result's claim criteria again under today's definition on its price, then start it.

    Every refusal is made here, with nothing spent or written: a cap above the host's run ceiling, nothing to grade
    again, a criterion that cannot be graded from what the cell stored, a ceiling that passes the cap or cannot be
    priced. It touches the claim criteria alone (``claims_only``): the result's check and judged dims are left as
    stored, a failed judged dim included, which has a re-judge of its own. A criterion with a web budget searches
    nothing: its web step reads the web checks the cell stored, so no web search is needed. The job grades them
    through :func:`~threetears.evals.run.regrade`, which admits them on the same cap again and holds each criterion to
    its ceiling; its result is the :class:`~threetears.evals.run.Regrade`, with the actual cost.

    The job's key keeps a second such job from starting in this process. In any process, the result's re-grade guard,
    which the job takes through :func:`~threetears.evals.run.lifecycle.rejudge_result`, refuses a job whose result
    another re-grade is applying to, by name, before any call or write: the job ends failed with that refusal.
    """
    eval_host = host.eval_host
    settings = host.launch.settings()
    result_id, scope_id, cap = params.result_id, caller.scope_id, params.max_regrade_cost_usd
    try:
        refuse_raised_ceiling(
            cap,
            configured=settings.max_cost_usd,
            name="max_regrade_cost_usd",
            configured_name=settings.name_of("max_cost_usd"),
        )
    except CeilingRaisedError as refused:
        raise ValidationFailedError(refused.fault, remedy=refused.remedy) from refused
    reported = await regrade(
        eval_host, result_id, scope_id, claims_only=True, claims_definition="current", max_cost_usd=cap
    )
    if not reported.claim_criteria:
        raise ValidationFailedError(
            f"result '{result_id}' holds no claim criterion graded under another definition than today's, nor one "
            "an earlier re-grade under today's lost: there is nothing to grade again",
            remedy="read its claim readings as they are",
        )

    async def work() -> Regrade:
        return await regrade(
            eval_host, result_id, scope_id, claims_only=True, apply=True, claims_definition="current", max_cost_usd=cap
        )

    label = f"result {result_id}"
    admitted = action_job_work(
        scope_id, action=_REGRADE_CLAIMS_ACTION, run=work, label=label, budget_s=DEFAULT_ACTION_JOB_BUDGET_S
    )
    # One re-grade of a result at a time: the key refuses a second job in this process at its start, before it is
    # admitted; the result's re-grade guard, held in the store, refuses one in any process when its work begins.
    return await start_job(
        host,
        AdmittedJob(
            work=admitted,
            kind="action",
            target_id=_REGRADE_CLAIMS_ACTION,
            label=label,
            key=f"{_REGRADE_CLAIMS_ACTION}:{scope_id}:{result_id}",
        ),
    )


async def _run_remeasure(host: OpsHost, caller: Caller, params: RunRemeasureParams) -> Remeasure:
    return await remeasure_run(host.eval_host, params.run_id, caller.scope_id, apply=params.store)


async def _runs_attest(host: OpsHost, caller: Caller, params: RunsAttestParams) -> Attested:
    eval_host = host.eval_host
    if params.coordinate == "served_model":
        assert params.served_model is not None  # RunsAttestParams: the served model's statement names the model
        return await attest_served_model(
            eval_host,
            params.run_ids,
            caller.scope_id,
            params.served_model,
            attested_by=caller.identity,
            note=params.attestation_note,
        )
    definitions = (
        params.measure_definitions
        if params.measure_definitions is not None
        else eval_host.profile.measures.definition_digests()
    )
    return await attest_measure_definitions(
        eval_host,
        params.run_ids,
        caller.scope_id,
        definitions,
        attested_by=caller.identity,
        note=params.attestation_note,
    )


async def _result_rate(host: OpsHost, caller: Caller, params: ResultRateParams) -> ResultRated:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            result_rate,
            rubric_dim=params.rubric_dim,
            score=params.score,
            reason=params.rating_reason,
            rater=caller.identity,
        ),
        eval_host,
        params.result_id,
        caller.scope_id,
    )


async def _result_rate_person(host: OpsHost, caller: Caller, params: ResultRatePersonParams) -> ResultRated:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            result_rate_person,
            rubric_dim=params.rubric_dim,
            score=params.score,
            reason=params.rating_reason,
            person=params.person,
            source=params.rating_source,
            collected_by=caller.identity,
            rated_at=params.rated_at,
        ),
        eval_host,
        params.result_id,
        caller.scope_id,
    )


async def _judge_second(host: OpsHost, caller: Caller, params: JudgeSecondParams) -> JobsStarted:
    return await judge_second(
        host,
        params.run_id,
        caller.scope_id,
        judge=params.judge(),
        sample_fraction=params.sample_fraction,
        seed=params.sample_seed,
        result_ids=params.result_ids,
    )


async def _judge_second_estimate(host: OpsHost, caller: Caller, params: JudgeSecondParams) -> SecondJudgeEstimate:
    return await judge_second_estimate(
        host,
        params.run_id,
        caller.scope_id,
        judge=params.judge(),
        sample_fraction=params.sample_fraction,
        seed=params.sample_seed,
        result_ids=params.result_ids,
    )


async def _judge_repeat(host: OpsHost, caller: Caller, params: JudgeRepeatParams) -> JobsStarted:
    return await judge_repeat(host, params.run_id, caller.scope_id, result_ids=params.result_ids)


async def _judge_repeat_estimate(host: OpsHost, caller: Caller, params: JudgeRepeatParams) -> JudgeRepeatEstimate:
    return await judge_repeat_estimate(host, params.run_id, caller.scope_id, result_ids=params.result_ids)


async def _judge_repeat_agreement(host: OpsHost, caller: Caller, params: JudgeRepeatParams) -> JudgeRepeatAgreement:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(judge_repeat_agreement, result_ids=params.result_ids),
        eval_host,
        params.run_id,
        caller.scope_id,
    )


async def _judge_drift_check(host: OpsHost, caller: Caller, params: JudgeDriftParams) -> JobsStarted:
    return await judge_drift_check(
        host, params.run_id, caller.scope_id, judge=params.judge(), result_ids=params.result_ids
    )


async def _judge_temperature(host: OpsHost, caller: Caller, params: JudgeTemperatureParams) -> JobsStarted:
    return await judge_temperature(
        host,
        params.run_id,
        caller.scope_id,
        selection=params.selection,
        repeats=params.repeats,
        result_ids=params.result_ids,
    )


async def _judge_temperature_estimate(
    host: OpsHost, caller: Caller, params: JudgeTemperatureParams
) -> JudgeTemperatureEstimate:
    return await judge_temperature_estimate(
        host,
        params.run_id,
        caller.scope_id,
        selection=params.selection,
        repeats=params.repeats,
        result_ids=params.result_ids,
    )


async def _run_delete(host: OpsHost, caller: Caller, params: RunDeleteParams) -> RunDeleted:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor, run_delete, eval_host, params.run_id, caller.scope_id, confirm=params.confirm
    )


async def _insights_list(host: OpsHost, caller: Caller, params: InsightsListParams) -> InsightListing:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(
            insights_list,
            subject_id=params.subject_filter,
            source_campaign_id=params.campaign_filter,
            cursor=params.cursor,
            limit=params.limit,
        ),
        eval_host,
        caller.scope_id,
    )


async def _insight_get(host: OpsHost, caller: Caller, params: InsightParams) -> InsightDetail:
    eval_host = host.eval_host
    return await run_blocking(eval_host.blocking_executor, insight_get, eval_host, params.insight_id, caller.scope_id)


async def _insight_delete(host: OpsHost, caller: Caller, params: InsightDeleteParams) -> InsightDeleted:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        partial(insight_delete, confirm=params.confirm),
        eval_host,
        params.insight_id,
        caller.scope_id,
    )


async def _analysis_delete(host: OpsHost, caller: Caller, params: AnalysisDeleteParams) -> AnalysisDeleted:
    eval_host = host.eval_host
    return await run_blocking(
        eval_host.blocking_executor,
        analysis_delete,
        eval_host,
        params.analysis_id,
        caller.scope_id,
        confirm=params.confirm,
    )


# --- the happy paths: what reaches each spend action's work, for the jobs conformance kit ---------------


async def _run_launch_path(stage: ConformanceStage) -> Mapping[str, Any]:
    return {
        "template_id": stage.sample.template_id,
        "subject_id": stage.sample.subject_id,
        "models": list(stage.sample.models),
        "k_runs": 1,
    }


async def _sweep_launch_path(stage: ConformanceStage) -> Mapping[str, Any]:
    return {
        "template_id": stage.sample.template_id,
        "subject_id": stage.sample.subject_id,
        "campaign_name": "jobs conformance sweep",
        "campaign_behavior": "conformance",
        "k_runs": 1,
        "arms": [{"model": stage.sample.models[0]}],
    }


async def _analysis_generate_path(stage: ConformanceStage) -> Mapping[str, Any]:
    run_id = await stage.finished_run()
    eval_host = stage.host.eval_host
    campaign = await run_blocking(
        eval_host.blocking_executor,
        partial(
            campaign_create,
            eval_host,
            CampaignDefinition(
                name="jobs conformance campaign",
                subject_id=stage.sample.subject_id,
                behavior="conformance",
                aspects=[{"label": "conformance", "run_ids": [run_id]}],
                exploratory=True,
            ),
            stage.caller.scope_id,
            created_by=stage.caller.identity,
        ),
    )
    return {"campaign_id": campaign.id}


#: The claim criterion a conformance re-grade grades again, and the definition its copy says it was graded under:
#: invented, and never today's.
_REGRADE_CRITERION = ClaimCriterion(
    name="conformance.regraded",
    judge="builtin",
    pages=PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
    repairs=RepairBudget(rounds=1, max_items_per_cell=2),
)
_EARLIER_DEFINITION = sha256(b"conformance: an earlier claim definition").hexdigest()


def _lost_under_an_earlier_definition(eval_host: EvalHost, run_id: str, scope_id: str) -> str:
    """Store a copy of the run, its template declaring the conformance criterion and one result that lost it under an
    earlier definition, its trace holding the claim evidence to grade it again from; that result's id. Blocking."""
    storage = eval_host.storage
    run = storage.load_eval_run(run_id, scope_id)
    assert run is not None and run.template_id is not None
    template = storage.load_template(run.template_id, scope_id)
    assert template is not None
    copied = template.model_copy(
        update={"id": str(uuid.uuid7()), "claim_criteria": [*template.claim_criteria, _REGRADE_CRITERION]}
    )
    storage.save_template(copied)
    copy = run.model_copy(
        update={
            "id": str(uuid.uuid7()),
            "template_id": copied.id,
            "template_digest": run_template_digest(copied, run),
        }
    )
    storage.save_eval_run(copy)
    evidence = ClaimEvidence(
        segmentation="conformance", segments=(Segment(text="The reading room opened in 1921.", unit=0),), documents=()
    )
    result = storage.query_eval_results(scope_id, run_id=run_id)[0]
    name = _REGRADE_CRITERION.name
    stored = result.model_copy(
        update={
            "id": str(uuid.uuid7()),
            "eval_run_id": copy.id,
            "claim_failures": {name: "provider_error"},
            "claim_failure_steps": {},
            "claim_fingerprints": {name: _EARLIER_DEFINITION},
            "claim_cut": cut_of(evidence),
            "has_trace": True,
        }
    )
    trace = EvalTrace(
        id=eval_trace_doc_id(stored.id),
        scope_id=scope_id,
        result_id=stored.id,
        eval_run_id=copy.id,
        claim_evidence=evidence,
    )
    storage.save_eval_result(stored, trace)
    return stored.id


async def _regrade_claims_path(stage: ConformanceStage) -> Mapping[str, Any]:
    """A result of a copy of the sample's finished run that lost a claim criterion under an earlier definition:
    grading it again under today's asks the judge, whatever the host's kind renders. Arranged in the stage host's own
    store, under the host's own run ceiling."""
    run_id = await stage.finished_run()
    eval_host = stage.host.eval_host
    result_id = await run_blocking(
        eval_host.blocking_executor, _lost_under_an_earlier_definition, eval_host, run_id, stage.caller.scope_id
    )
    return {"result_id": result_id, "max_regrade_cost_usd": stage.host.launch.settings().max_cost_usd}


async def _second_judge_path(stage: ConformanceStage) -> Mapping[str, Any]:
    return {"run_id": await stage.finished_run(), "second_judge_model": stage.sample.second_judge_model}


async def _writer_pairwise_path(stage: ConformanceStage) -> Mapping[str, Any]:
    """A campaign of two arms over the sample's finished run, the control the run and the candidate a copy of it under
    another model, each result's page stored as a document that speaks for itself: a pairwise pass over it asks the
    judge about every case's two pages, whatever the host's kind renders. Arranged in the stage host's own store.

    The pass refuses a judge the host places in a writer's family, and a sample's judge may share its candidate's, so
    where the host places them together the pair is scored by the sample's second judge (:func:`_pair_judge`)."""
    run_id = await stage.finished_run()
    eval_host = stage.host.eval_host
    family, second = stage.host.model_family, stage.sample.second_judge_model
    campaign_id = await run_blocking(
        eval_host.blocking_executor,
        partial(_paired_campaign, family=family, second_judge=second),
        eval_host,
        run_id,
        stage.caller.scope_id,
        stage.caller.identity,
    )
    return {"campaign_id": campaign_id, "candidate": "candidate"}


def _pair_judge(own: str, second: str, writers: Sequence[str], family: Callable[[str], str | None] | None) -> str:
    """The judge the kit's pair is scored by: the run's own, unless the host places it in a writer's family, then the
    sample's second judge, as the pass's family check reads them
    (:func:`~threetears.evals.ops.report_writer.writer_launch.judge_family_check`).

    :raises ValidationFailedError: The host places both judges in a writer's family, so no pair the kit builds passes.
    """
    if family is None:
        return own
    for judge in (own, second):
        placed = family(judge)
        if placed is None or all(family(writer) != placed for writer in writers):
            return judge
    raise ValidationFailedError(
        f"the sample's judge {own!r} and its second judge {second!r} are both of a candidate model's family, so the "
        "pairwise pass refuses every pair the kit builds",
        remedy="name a second judge of another family than the sample's candidate models (second_judge_model)",
    )


def _paired_campaign(
    eval_host: EvalHost,
    run_id: str,
    scope_id: str,
    created_by: str,
    *,
    family: Callable[[str], str | None] | None,
    second_judge: str,
) -> str:
    """Store the candidate arm beside the finished run, and the campaign naming both; its id. Blocking.

    Where the pair is scored by the second judge, the control is a copy of the run under that judge too, so both arms
    name one scoring judge."""
    storage = eval_host.storage
    run = storage.load_eval_run(run_id, scope_id)
    assert run is not None and run.judge_model is not None  # the stage's run finished judged, so its record is stored
    writers = [run.candidate_model, f"{run.candidate_model} (paired)"]
    judge = _pair_judge(run.judge_model, second_judge, writers, family)
    control = (
        run if judge == run.judge_model else run.model_copy(update={"id": str(uuid.uuid7()), "judge_model": judge})
    )
    # Another model and no recorded lever map: the copy's key is derived as a reader derives it, so it is its own arm.
    candidate = run.model_copy(
        update={
            "id": str(uuid.uuid7()),
            "candidate_model": writers[1],
            "judge_model": judge,
            "variant_levers": None,
            "identity_version": None,
        }
    )
    identity = resolve_variant_identity(run=candidate, profile=eval_host.profile)
    if control is not run:
        storage.save_eval_run(control)
    storage.save_eval_run(candidate)
    for result in storage.query_eval_results(scope_id, run_id=run_id):
        mine = (
            result if control is run else result.model_copy(update={"id": str(uuid.uuid7()), "eval_run_id": control.id})
        )
        paired = result.model_copy(
            update={
                "id": str(uuid.uuid7()),
                "eval_run_id": candidate.id,
                "model": candidate.candidate_model,
                "variant_key": identity.variant_key,
                "identity_version": identity.identity_version,
            }
        )
        for arm, stored in (("control", mine), ("candidate", paired)):
            page = JudgeEvidence(
                case_material=f"The facts of case {stored.test_case_id}.",
                artifact=f"The {arm} arm's page on case {stored.test_case_id}.",
            )
            trace = EvalTrace(
                id=eval_trace_doc_id(stored.id),
                scope_id=scope_id,
                result_id=stored.id,
                eval_run_id=stored.eval_run_id,
                judge_evidence=page,
                judged_artifact=JudgedArtifact.DOCUMENT,
            )
            storage.save_eval_result(stored, trace)
    models = [control.candidate_model, candidate.candidate_model]
    design = {
        "axes": [{"axis_id": "model", "values": [{"content": model, "display": model} for model in models]}],
        "held_fixed": {"stimulus": "controlled", "apparatus": "commissioned"},
    }
    campaign = campaign_create(
        eval_host,
        CampaignDefinition(
            name="jobs conformance pairs",
            subject_id=control.subject_snapshot.subject_id,
            behavior="conformance",
            arms=[
                {"label": "control", "role": "control", "from_run_ids": [control.id]},
                {"label": "candidate", "role": "candidate", "from_run_ids": [candidate.id]},
            ],
            aspects=[{"label": "pairs", "run_ids": [control.id, candidate.id], "design": design}],
        ),
        scope_id,
        created_by=created_by,
    )
    return campaign.id


async def _judge_repeat_path(stage: ConformanceStage) -> Mapping[str, Any]:
    return {"run_id": await stage.finished_run()}


async def _judge_temperature_path(stage: ConformanceStage) -> Mapping[str, Any]:
    return {"run_id": await stage.finished_run(), "selection": "all", "repeats": 2}


def _cancelled_before_its_cells(storage: EvalStorage, run_id: str, scope_id: str) -> None:
    """Leave a finished run as an operator's cancel before any of its cells landed would have left it.

    A resume needs a run with cells left to run. Interrupting a live run to get one races its cells — a cancel landing
    after the last of them leaves nothing to resume — so the sample's finished run is written as that cancel leaves a
    run instead: its rows gone, and its record ``cancelled`` with nothing persisted. Only the host's store is touched.
    """
    for result_id in storage.query_eval_result_ids_by_run(run_id, scope_id):
        storage.delete_eval_result(result_id, scope_id)
    run, etag = storage.load_eval_run_with_etag(run_id, scope_id)
    assert run is not None  # the stage's run finished, so its record is stored
    cancelled = run.model_copy(
        update={
            "status": "cancelled",
            "cancellation_reason": "the jobs conformance kit cancelled it before its cells ran",
            "completeness": None,
            "progress": {},
        }
    )
    storage.save_eval_run(cancelled, if_match=etag)


async def _job_resume_path(stage: ConformanceStage) -> Mapping[str, Any]:
    run_id = await stage.finished_run()
    eval_host = stage.host.eval_host
    await run_blocking(
        eval_host.blocking_executor, _cancelled_before_its_cells, eval_host.storage, run_id, stage.caller.scope_id
    )
    return {"job_id": run_job_id(run_id)}


# --- the catalogue -----------------------------------------------------------------------------------

#: The help index's groups, in the order a piece of work meets them.
DISCOVER = "Find what is there"
RUN = "Run and watch"
ANALYSE = "Analyse and report"
CURATE = "Curate"


def _engine_actions() -> tuple[Action, ...]:
    """The engine's actions, in the order help lists them.

    :return: The actions.
    """
    run_id, campaign_id, analysis_id = "0193a1b2-run", "0193a1b2-campaign", "0193a1b2-analysis"
    insight_id = "0193a1b2-insight"
    writer_template_id, writer_case_id = "tmpl-writer", "0193a1b2-writer-case"
    return (
        Action(
            name="templates_list",
            summary="List the scope's active templates — what a launch can run.",
            workflow=DISCOVER,
            permission="read",
            params=NoParams,
            result=TemplateListing,
            handler=_templates_list,
            render=render.render_model,
            example={},
        ),
        Action(
            name="judge_configs_list",
            summary="List the scope's judge configs — the versioned prompts a second judge or a launch can name.",
            workflow=DISCOVER,
            permission="read",
            params=JudgeConfigsListParams,
            result=JudgeConfigListing,
            handler=_judge_configs_list,
            render=render.render_model,
            example={"dim_filter": "helpfulness"},
            detail=(
                "Each config asks a judge for one dimension, with its prompt, and may pin the judge model and "
                "temperature for it. A second judge's second_judge_config_ids maps a dimension to one of these ids. "
                "Configs are authored by the host, not through an action; only the active version of each is listed."
            ),
        ),
        Action(
            name="runs_list",
            summary="List the scope's runs, newest first.",
            workflow=DISCOVER,
            permission="read",
            params=RunsListParams,
            result=RunListing,
            handler=_runs_list,
            render=render.render_model,
            example={"status": "completed"},
            detail=(
                "Paged: each call reads limit stored runs (100 unless named) and returns next, the cursor for the "
                "page after; call again with cursor=next, and the same filters, until next is None to read every "
                "run. The status and archive filters are part of the read; label and spend_mode_filter run over "
                "the page, so a narrowed page can list fewer runs than limit while next is set, and filtered says "
                "how many it left out. spend_mode_filter lists the runs launched for one purpose (apparatus, "
                "decision, monitoring), or not_stated for the runs stored before a launch recorded one. A stored run "
                "this build cannot read is left out and counted in unreadable rather than failing the listing; "
                "runs_unreadable names each with why. Its labels and mode cannot be read, so the count is not "
                "narrowed by either."
            ),
        ),
        Action(
            name="runs_unreadable",
            summary="List the scope's stored runs this build cannot read, each with why.",
            workflow=DISCOVER,
            permission="read",
            params=RunsUnreadableParams,
            result=UnreadableRunsListing,
            handler=_runs_unreadable,
            render=render.render_model,
            example={},
            detail=(
                "Read from every stored run of the scope on each call, any status, archived included, never stored: "
                "each run document this build's model refuses, with the fields it refused and why. A row that "
                "does not read never stops the rest from being read. Stranded ones were stored pending or running: "
                "the boot sweep counts them unreadable and can never settle them. runs_list leaves every row named "
                "here out and counts it; every other read that reaches one refuses, naming this action. run_delete "
                "removes one from its stored row. Most useful after an upgrade, when the corpus has outlived the "
                "model that wrote it."
            ),
        ),
        Action(
            name="sweep_launch",
            summary="Launch arms that differ beyond the model into one campaign, as one job.",
            workflow=RUN,
            permission="spend",
            params=SweepLaunchParams,
            result=JobsStarted,
            handler=_sweep_launch,
            happy_path=_sweep_launch_path,
            example={
                "template_id": "tmpl-1",
                "subject_id": "subject-1",
                "campaign_name": "prompt bake-off",
                "campaign_behavior": "accuracy",
                "arms": [
                    {"model": "model-a", "label": "terse", "overlays": {"style": "terse"}},
                    {"model": "model-a", "label": "verbose", "overlays": {"style": "verbose"}},
                ],
            },
            long_running=True,
            detail=(
                "Every arm is refused up front if its launch would be. arm_schedule says how the arms share time: "
                "interleaved (the default) prepares every arm and starts them as one launch whose cases are taken in "
                "turn, case by case; sequential launches one arm after another; concurrent launches every arm at once, "
                "each at its own width. Each run joins the campaign as it is created. job_poll on the sweep's job "
                "counts the arms launched and finished; one job_cancel stops the arms in flight and launches none "
                "after. An arm refused at its launch, or whose run ends failed, ends the sweep failed; launched in "
                "order, no arm is launched after it. The judge and simulator are the sweep's unless an arm names its "
                "own: where the sweep names none, the role's default is resolved once for every arm."
            ),
        ),
        Action(
            name="case_sets_list",
            summary="List the scope's named case sets, every version — what a launch can target by name.",
            workflow=DISCOVER,
            permission="read",
            params=CaseSetsListParams,
            result=CaseSetListing,
            handler=_case_sets_list,
            render=render.render_model,
            example={},
        ),
        Action(
            name="case_set_mint",
            summary="Store the next version of a named case set: a template's cases, frozen in order.",
            workflow=RUN,
            permission="write",
            params=CaseSetMintParams,
            result=CaseSetLine,
            handler=_case_set_mint,
            render=render.render_model,
            example={"case_set": "smoke", "template_id": "tmpl-1", "test_case_ids": ["case-1", "case-2"]},
            detail=(
                "Append-only: a new name starts at v1 and every change is the next version, so a launch naming "
                "smoke v1 (run_launch's case_set_name and case_set_version) runs the same cases however the template "
                "changes. A list the latest version already holds is refused."
            ),
        ),
        Action(
            name="campaigns_list",
            summary="List the scope's campaigns — the sets of runs an analysis reads.",
            workflow=DISCOVER,
            permission="read",
            params=CampaignsListParams,
            result=CampaignListing,
            handler=_campaigns_list,
            render=render.render_model,
            example={},
            detail=(
                "Paged: each call reads limit campaigns (100 unless named) and returns next, the cursor for the page "
                "after; call again with cursor=next, and the same filter, until next is None to read every "
                "campaign. What an exploratory "
                "campaign feeds is read among every campaign of the scope, whatever page it is on."
            ),
        ),
        Action(
            name="run_launch",
            summary="Launch a template's runs, one per model, as one job to poll: its arms prepared, its runs run.",
            workflow=RUN,
            permission="spend",
            params=RunLaunchParams,
            result=JobsStarted,
            handler=_run_launch,
            happy_path=_run_launch_path,
            example={"template_id": "tmpl-1", "subject_id": "subject-1", "models": ["model-a", "model-b"]},
            long_running=True,
            detail=(
                "Every run spends against its cost cap: the host's, or max_cost_usd, which may only lower it — a "
                "max_cost_usd above the host's ceiling is refused. A launch the "
                "process cannot admit, or the template's kind cannot honour, is refused before anything starts. "
                "Every arm is priced in the call; the job then prepares the arms and runs them. n_variations "
                "generates that many new cases first, in the job, shared by every arm; a template's llm axis is "
                "written by variation_model, whose calls run before the runs start, are priced against the host's "
                "out-of-run cap and are outside every run's cost cap. job_poll on the launch's job names its runs "
                "once they start (run_ids) and counts them finished; the job ends when every run has, and one "
                "job_cancel stops them all. Several models are interleaved by default (arm_schedule): every arm runs "
                "at once, their cases taken in turn under one width, which costs nothing and absorbs a provider's bad "
                "minute across every arm; each run records the schedule it ran under."
            ),
        ),
        Action(
            name="launch_estimate",
            summary="Estimate what a run_launch would cost, from what the scope's runs have spent.",
            workflow=RUN,
            permission="read",
            params=LaunchEstimateParams,
            result=LaunchEstimate,
            handler=_launch_estimate,
            render=estimate_text,
            example={"template_id": "tmpl-1", "subject_id": "subject-1", "models": ["model-a", "model-b"], "k_runs": 3},
            detail=(
                "Takes run_launch's own arguments and prices them by the launch's own rule: each arm planned by its "
                "kind (its cases, its model, its judges and simulator) and priced by the host's launch pricer, held to "
                "the cap the launch would hold it to. Every refusal the launch makes before pricing is returned as an "
                "error, as run_launch returns it; an arm the launch would refuse on its price is reported with the "
                "refusal, word for word. n_test_cases prices a hypothetical grid instead of each plan's cases; the "
                "generation calls a generating launch makes first are priced by the launch itself. Pass the structured "
                "result to scope_pivot as predicted_cost after the runs land, to set each prediction beside the cost "
                "observed. Beside the price, detectable_effect states per reading the smallest difference the paired "
                "comparison would find at 80% power, from earlier runs of the template's variance, or why it cannot. "
                "Spends nothing."
            ),
        ),
        Action(
            name="job_poll",
            summary="Read where a job stands — a launch, a run, a sweep, a generation, a judge pass — and its result.",
            workflow=RUN,
            permission="read",
            params=JobParams,
            result=JobStatus,
            handler=_job_poll,
            render=render.render_job_status,
            example={"job_id": f"run:{run_id}"},
        ),
        Action(
            name="job_cancel",
            summary="Ask a running job to stop; poll to see it land as cancelled.",
            workflow=RUN,
            permission="write",
            params=JobCancelParams,
            result=JobStatus,
            handler=_job_cancel,
            render=render.render_job_status,
            example={"job_id": f"run:{run_id}", "reason": "wrong template"},
        ),
        Action(
            name="job_resume",
            summary="Resume an interrupted run, sweep or launch as itself: lost, cancelled, or stopped by a budget.",
            workflow=RUN,
            permission="spend",
            params=JobResumeParams,
            result=JobsStarted,
            handler=_job_resume,
            happy_path=_job_resume_path,
            example={"job_id": f"run:{run_id}"},
            long_running=True,
            detail=(
                "Takes a job id as jobs_resumable lists it: 'run:<run id>', 'sweep:<sweep id>' or 'launch:<launch id>'. "
                "A run continues as itself: only the cells it has not measured run (a cell a cancel cut short runs "
                "again), in its own order, its spend so far counting toward its cost cap, and it ends completed with "
                "pass^k over its whole case set. A sweep or a launch continues as a whole: each arm's unfinished run "
                "continues as itself, each arm of a sweep that never launched is launched as the sweep would have, an "
                "arm that ended is left alone, and the arm schedule is kept (interleaved arms take their cells in turn "
                "in their original order). Refused in the call, with nothing spent, when the job completed, failed or "
                "is still live, and when a launch of any of its runs now would measure otherwise than it did (what "
                "it froze of its template, a context component, a variant lever, a judge or simulator pin, the "
                "apparatus): every difference of every arm is named. A deploy that changes only the host's labels, "
                "and a template edit that changes nothing a run measures, are no difference; the run records each. A run its budget stopped at its cap needs max_cost_usd above what it spent; given for "
                "a sweep or a launch, it caps every arm. Each resume is recorded as a new lifetime on each run, and on "
                "a sweep. Nothing is ever resumed without this call."
            ),
        ),
        Action(
            name="jobs_resumable",
            summary="List the interrupted runs, sweeps and launches job_resume would take up, with how each ended.",
            workflow=RUN,
            permission="read",
            params=NoParams,
            result=ResumableJobs,
            handler=_jobs_resumable,
            render=render.render_model,
            example={},
            detail=(
                "Each run in the scope that was lost, cancelled by an operator, or stopped by its budget or its "
                "provider account; never one that completed or failed, or is still live. For each: its job id for "
                "job_resume, how it ended and why, its cells done and expected, what it has spent and its cost cap, "
                "and how many process lifetimes it has spanned. A run its budget stopped at its cap carries a note "
                "naming the max_cost_usd it needs. Each sweep and launch that was lost, cancelled or timed out is "
                "listed once, under groups, with each arm's state and each run a resume takes up with it; those runs "
                "are not listed again on their own. Whether a run would still measure as it did is not checked here: "
                "job_resume checks it before anything is spent. Spends nothing and resumes nothing; a host reads it "
                "at boot to offer resumes."
            ),
        ),
        Action(
            name="run_get",
            summary="Summarise one run: how it ended, how its results came out, each measure's mean.",
            workflow=RUN,
            permission="read",
            params=RunParams,
            result=EvalSummary,
            handler=_run_get,
            render=EvalSummary.render,
            example={"run_id": run_id},
        ),
        Action(
            name="results_list",
            summary="List one run's results, a light row each — case, repeat, condition, headline measures — paged.",
            workflow=RUN,
            permission="read",
            params=ResultsListParams,
            result=ResultListing,
            handler=_results_list,
            render=partial(render.render_results, default_limit=_RESULTS_PAGE_DEFAULT),
            example={"run_id": run_id, "condition_filter": "candidate_fail"},
            detail=(
                "Ordered by case, then repeat, then result id, so a finished run pages the same way every time; "
                "pass next_offset as offset for the next page. condition_filter narrows to the results that "
                "counted as delivered (ok), as a hard fail (candidate_fail) or not at all (infra_exclude), and "
                "total counts what matched across every page. A run not in the caller's scope is not found. "
                "result_get reads one row's result whole."
            ),
        ),
        Action(
            name="result_get",
            summary="Read one stored result: its record, usage rows and condition, and one part of its trace.",
            workflow=RUN,
            permission="read",
            params=ResultGetParams,
            result=ResultDetail,
            handler=_result_get,
            render=render.render_result,
            example={"result_id": "0193a1b2-result"},
            detail=(
                "part record (the default) returns the output documents exactly as the candidate's kind stored "
                "them, beside the call ledger (only the calls the kind recorded as succeeded) and the world's end "
                "state. What an output document says about each call is whatever the kind wrote: a failed call "
                "appears there only when the kind records failures. part judge returns what the judge was sent, "
                "and part spans the stored spans; the default leaves both out, text and data alike, since either "
                "can outweigh the rest. The condition is resolved as every surface resolves it, with the sentence "
                "a reader must not miss. A result not in the caller's scope is not found; results_list names a "
                "run's results."
            ),
        ),
        Action(
            name="campaign_create",
            summary="Create a campaign: one question asked of its arms, measured on one or more aspects.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignCreateParams,
            result=CampaignLine,
            handler=_campaign_create,
            render=render.render_model,
            example={
                "name": "model bake-off",
                "subject_id": "subject-1",
                "behavior": "accuracy",
                "question": "Is model-b as accurate as model-a?",
                "aspects": [
                    {
                        "label": "accuracy",
                        "margin": 5,
                        "design": {
                            "axes": [
                                {
                                    "axis_id": "model",
                                    "values": [
                                        {"content": "model-a", "display": "model-a"},
                                        {"content": "model-b", "display": "model-b"},
                                    ],
                                }
                            ],
                            "held_fixed": {"stimulus": "controlled", "apparatus": "commissioned"},
                        },
                    }
                ],
                # A floor, which a confirmation's campaign declares for the criterion it confirms (its remedy step
                # leaves floors to the taker).
                "floors": [{"aspect": "accuracy", "clause": {"kind": "rate_drop", "max_points": 10}}],
                "campaign_arms": [
                    {"label": "model-a", "role": "control", "coordinates": {"model": "model-a"}},
                    {"label": "model-b", "coordinates": {"model": "model-b"}},
                ],
            },
            detail=(
                "A campaign asks one question of its arms and measures it on its aspects: each a template and the "
                "runs gathered on it, with the design those runs answer and a margin, the drop below the control you "
                "accept there: a version shown within it is no worse than the margin. A design is refused, naming why, when this host "
                "cannot honour it: an axis it does not declare, a bar looser than the registered one. Create it before "
                "launching: declare each arm by coordinates (a level of each axis), launch, then campaign_runs_add. "
                "Each run joins the arm at its levels, its first run fixing the arm's stack, and a control and margin "
                "declared before the first result are not reported as set late. Or name an arm "
                "from runs already made, which must all carry one variant key. "
                "Floors warn when a candidate crosses a line on an aspect; they never block. aspects_from adopts "
                "other campaigns' aspects whole, each keeping when its design was declared; what is added at "
                "adoption is dated now. A campaign with no settled question says exploratory: true instead of "
                "declaring any design — exactly one of the two, never neither, never both — and its report and "
                "analysis say once that its readings confirm nothing. An exploratory campaign still names its arms "
                "if it likes (labels, short names), and marks one as its reference (reference: true) rather than a "
                "control: listed first and drawn against by a blind pair read, with nothing tested against it."
            ),
        ),
        Action(
            name="campaign_update",
            summary="Rename or redescribe a campaign, or declare, amend or withdraw its declaration before its first run.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignUpdateParams,
            result=CampaignLine,
            handler=_campaign_update,
            render=render.render_model,
            # Names the control, the change a remedy step leaves to its taker (name_control), so the step's call
            # completed from this example is one the action takes.
            # Beside a description, since a declaration is frozen once the campaign holds the run a control is from.
            example={
                "campaign_id": campaign_id,
                "description": "model-a, the model in production, is the control.",
                "control_from_run_id": run_id,
            },
            detail=(
                "Changes only what it is sent: name, description, question, aspects (replacing them whole, holding "
                "no runs), floors, short_names (what a page prints for each aspect), arm_short_names (for each named arm) and volume_per_month. A declaration it writes is validated and gated as campaign_create's is, and "
                "dated now. Aspects none of which declares a design withdraw the declaration, only beside "
                "exploratory: true, which clears the question, floors and arms too; exploratory: true beside a "
                "design is refused. campaign_arms replaces the campaign's arms whole: an exploratory one's at any time "
                "(labels, short names, one reference, no control), a declared one's by coordinates while it holds no "
                "run. control_from_run_id names one of the campaign's runs whose variant becomes the "
                "control arm, resolved for you; null clears it. Once any aspect holds a run the declaration is "
                "frozen: question, aspects, arms and floors are refused in any form, and so is re-pointing or clearing a "
                "control, which may be named once while none is; name, description, short_names, arm_short_names and volume_per_month stay editable, and an "
                "amended declaration is a new campaign (campaign_create, adopting the aspects it keeps). Runs join "
                "and leave through campaign_runs_add and campaign_runs_remove."
            ),
        ),
        Action(
            name="campaign_runs_add",
            summary="Put runs in a campaign's aspect — runs launched after it was created, or measured on their own first.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignRunsParams,
            result=CampaignLine,
            handler=_campaign_runs_add,
            render=render.render_model,
            example={"campaign_id": campaign_id, "run_ids": [run_id]},
            detail=(
                "Each run joins the aspect named, or the one aspect gathered on the template it ran; a run no aspect "
                "or several aspects could take is refused, naming them, and then none is added. A run already in "
                "that aspect is not added twice, and is put on its arm if it is on none; one in another aspect, or "
                "outside the caller's scope, is refused. "
                "On a campaign that declares its arms by coordinates, each run also joins the arm at its levels: one "
                "at no arm's levels, or set up otherwise than that arm's first run, is refused, naming the arms or "
                "the levers that differ. Where no control is declared, campaign_update can name one from a run."
            ),
        ),
        Action(
            name="campaign_runs_remove",
            summary="Take runs out of a campaign; the runs and their results stay, in any other campaign too.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignRunsParams,
            result=CampaignLine,
            handler=_campaign_runs_remove,
            render=render.render_model,
            example={"campaign_id": campaign_id, "run_ids": [run_id]},
            detail=(
                "Membership only: nothing is deleted. Each run leaves the aspect holding it. A run the campaign (or "
                "the named aspect) does not hold is refused, and then none is removed. An arm is a variant, not a "
                "run, so it stays named; where no remaining run carries it, the report says the arm is unobserved."
            ),
        ),
        Action(
            name=CAMPAIGN_RECORD_ACTION,
            summary="Record a call on a campaign: the arm decided, why, who made it, and each warning it overrides.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignRecordParams,
            result=CampaignCallLine,
            handler=_campaign_record,
            render=render.render_model,
            example={
                "campaign_id": campaign_id,
                "arm": "v2",
                "call_reason": "Tone matters more this quarter.",
                "made_by": "model",
                "call_model": "anthropic/claude-opus",
                "on_behalf_of": "ana@example.com",
            },
            detail=(
                "Code reports, the writer recommends, a person decides: this records the decision, beside code's "
                "readings, never in place of them. The arm is matched by its variant key, which is what is recorded. "
                "It is read against the readings of the page it will appear on, never the report's words: with "
                "analysis_id, that analysis's (it must be the one the campaign's page reports), else the evidence as "
                "it stands. An arm with a broken floor is recorded only when floors_overridden names each such "
                "floor's key, and an arm that missed an absolute bar only when bars_overridden names each such bar; "
                "naming one the arm did not break or miss is refused. A measurement (one arm) has nothing to decide, "
                "so it is refused. In a choice, an arm shown behind another is never refused: the page warns of each "
                "such pair beside the call. A new call replaces the earlier one; the campaign's page states the call, "
                "who made it and when, every warning it overrides, and how many runs joined since. call_reason is "
                "recorded as the call's reason. made_by says whether a person or a model decided: a person's call "
                "names them in person and is recorded only when the host vouches that you relay their call (refused, "
                "403, otherwise, and nothing is written); a model's names call_model, and on_behalf_of where it "
                "decided for someone. A call that says neither is never read as a person's."
            ),
        ),
        Action(
            name=CAMPAIGN_DISPOSITION_ACTION,
            summary="Record what was decided about one arm: advanced, not advanced or stopped, why, and who decided.",
            workflow=ANALYSE,
            permission="write",
            params=CampaignDispositionParams,
            result=ArmDispositionLine,
            handler=_campaign_disposition,
            render=render.render_model,
            example={
                "campaign_id": campaign_id,
                "arm": "v2",
                "disposition": "not_advanced",
                "disposition_reason": "Behind v1 on tone (0.42 against 0.61); no further spend.",
                "made_by": "model",
                "call_model": "anthropic/claude-opus",
                "on_behalf_of": "ana@example.com",
            },
            detail=(
                "A screen ends with a decision about each arm, not one winner: this records one, on a declared or an "
                "exploratory campaign. It never removes the arm: its readings stay in every table, and the campaign's "
                "page prints each arm's decision beside them, who made it, when and why. The decision is recorded "
                "with the campaign's runs and its evidence's fingerprint, so the page flags it once a run joins or "
                "the evidence changes after it: how a wrong stop is caught. With analysis_id it is read against that "
                "analysis's readings (it must be the one the campaign's page reports), else the evidence as it "
                "stands. A new disposition on an arm replaces that arm's earlier one and leaves the others'. An arm "
                "the campaign does not have is refused, and so is a blank disposition_reason. An arm adopted is the "
                "campaign's call (campaign_record). made_by says whether a person or a model decided: a person's "
                "names them in person and is recorded only when the host vouches that you relay their decision "
                "(refused, 403, otherwise, and nothing is written); a model's names call_model, and on_behalf_of "
                "where it decided for someone. One that says neither is never read as a person's."
            ),
        ),
        Action(
            name="analysis_generate",
            summary="Write a campaign's report with the analyst and the report editor (paid model turns), as a job to poll.",
            workflow=ANALYSE,
            permission="spend",
            params=AnalysisGenerateParams,
            result=JobsStarted,
            handler=_analysis_generate,
            happy_path=_analysis_generate_path,
            example={"campaign_id": campaign_id},
            long_running=True,
            detail=(
                "The report writer writes the analysis: the campaign's evidence is frozen as a snapshot, the analyst "
                "drafts a report document on it with the evals_analyst tool, the report editor reviews it, and the "
                "analyst revises, up to two revisions. Every turn runs on the host's analyst model and is admitted "
                "against the host's report budget, which no caller can raise; the job is bounded by the host's time "
                "limit. Refused before any spend when the host set no report budget, its analyst model cannot be "
                "priced, or a generation of the campaign is already running; refused before anything is sent when "
                "the campaign has no evidence. A stored report is linked by an analysis (basis doc) with an insight "
                "per durable claim; an ending that stores nothing ends the job failed with why. The spend is "
                "ledgered under purpose analysis, so scope_out_of_run_spend reads it; the job's record is the "
                "generation attempt, written however it ends. analysis_estimate states the budget first, without "
                "spending."
            ),
        ),
        Action(
            name="analysis_estimate",
            summary="State the report budget a campaign's analysis generation would be held to, without spending.",
            workflow=ANALYSE,
            permission="read",
            params=AnalysisGenerateParams,
            result=AnalysisGenerationEstimate,
            handler=_analysis_estimate,
            render=render.render_model,
            example={"campaign_id": campaign_id},
            detail=(
                "The generation's own checks in its call, so would_start is analysis_generate's start: cap_usd is the "
                "host's report budget in dollars (none for a token and turn budget; bound says it in words), the bound "
                "on every turn, and max_calls the most turns the writer can send. It reads no run: the campaign's "
                "evidence is checked when the job freezes it (unchecked). Makes no model call."
            ),
        ),
        Action(
            name="judge_second",
            summary="Ask a second judge to score a seeded share of a finished run's judged results, as a job; read agreement.",
            workflow=ANALYSE,
            permission="spend",
            params=JudgeSecondParams,
            result=JobsStarted,
            handler=_judge_second,
            long_running=True,
            happy_path=_second_judge_path,
            example={"run_id": run_id, "second_judge_model": "judge/other", "sample_fraction": 0.5},
            detail=(
                "The evidence each result's judge read, sent to the second judge: the run's scores are never changed, "
                "and each second score is recorded beside the first it pairs with. Every call is priced and admitted "
                "against the host's out-of-run cap before the first is sent, and ledgered under purpose second_judge "
                "— measurement cost, never the candidate's. Returns per-dimension n, exact agreement and kappa "
                "(quadratic on 1-5, unweighted on pass/fail; undefined says why), and the drift between the judges — "
                "job_poll's result once the job completes. Refused in the call, with nothing spent, when the run "
                "cannot be asked about or the cap refuses. judge_second_estimate prices it first without spending."
            ),
        ),
        Action(
            name="judge_second_estimate",
            summary="Price a second judge's pass over a run against the host's out-of-run cap, without spending.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeSecondParams,
            result=SecondJudgeEstimate,
            handler=_judge_second_estimate,
            render=render.render_model,
            example={"run_id": run_id, "second_judge_model": "judge/other", "sample_fraction": 0.5},
            detail="The pass's own collection, sample and admission, so would_start is judge_second's answer.",
        ),
        Action(
            name="judge_repeat",
            summary="Ask a finished run's own judge to score its results again, as a job, to measure its self-agreement.",
            workflow=ANALYSE,
            permission="spend",
            params=JudgeRepeatParams,
            result=JobsStarted,
            handler=_judge_repeat,
            long_running=True,
            happy_path=_judge_repeat_path,
            example={"run_id": run_id},
            detail=(
                "The same judge, prompt and request the run recorded, sent the evidence each result's judge first "
                "read: every scored dim is asked again and the answer recorded beside the first score, which is "
                "never changed. A judge that takes no temperature is asked as it was first, at its own default. "
                "Every call, parse retries included, is priced and admitted against the host's out-of-run cap before "
                "the first is sent, and ledgered under purpose judge. job_poll's result, once the job completes, is "
                "the JudgeRepeatReport: the results repeated, the scores answered and unanswered, what was left out "
                "and why, and the spend. result_get shows each result's repeats beside its scores, and the "
                "separation tier reads the judge's self-agreement from them. Refused in the call, with nothing spent, "
                "when the run cannot be repeated (still running, its judging not recorded or asked differently "
                "today) or the cap refuses. judge_repeat_estimate prices it first without spending."
            ),
        ),
        Action(
            name="judge_repeat_estimate",
            summary="Price repeating a run's judge scores against the host's out-of-run cap, without spending.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeRepeatParams,
            result=JudgeRepeatEstimate,
            handler=_judge_repeat_estimate,
            render=render.render_model,
            example={"run_id": run_id},
            detail="The repeat's own collection and admission, so would_start is judge_repeat's answer.",
        ),
        Action(
            name="judge_repeat_agreement",
            summary="Read how a run's judge agreed with itself over its recorded repeats, per dimension; no call.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeRepeatParams,
            result=JudgeRepeatAgreement,
            handler=_judge_repeat_agreement,
            render=render.render_model,
            example={"run_id": run_id},
            detail=(
                "Reads the repeats judge_repeat recorded on the run's results (every result, or those named) and "
                "returns, per dimension and judge, n, exact agreement and kappa (quadratic-weighted too on 1-5) — "
                "the figures the separation tier reads — with the can't-tell repeats counted as disagreements, and "
                "on a pass/fail dimension how many paired scores passed and failed on each side. A repeat whose "
                "judge, config, temperature or request settings differ from its first score's is not paired and is "
                "listed with why. No dimension means nothing was repeated: the judge's consistency is unmeasured, "
                "not zero. Makes no model call."
            ),
        ),
        Action(
            name="judge_drift_check",
            summary="Re-score every judged result of a run under a changed judge, as a job; read how far each moved.",
            workflow=ANALYSE,
            permission="spend",
            params=JudgeDriftParams,
            result=JobsStarted,
            handler=_judge_drift_check,
            long_running=True,
            happy_path=_second_judge_path,
            example={"run_id": run_id, "second_judge_model": "judge/new"},
            detail=(
                "judge_second over the whole set. The run's judge, as it recorded it, is the first configuration; "
                "the second names the changed one. Each dimension's movement is read over cases with an interval, "
                "Holm-adjusted over the dimensions: separated, not separated or untested. It detects movement "
                "between the judges, never which is right. The stored scores are never changed. job_poll returns the "
                "read once the job completes."
            ),
        ),
        Action(
            name="judge_temperature",
            summary="Re-judge a run's borderline cases at temperature 0 and at the provider default, as a job; compare.",
            workflow=ANALYSE,
            permission="spend",
            params=JudgeTemperatureParams,
            result=JobsStarted,
            handler=_judge_temperature,
            long_running=True,
            happy_path=_judge_temperature_path,
            example={"run_id": run_id, "repeats": 5},
            detail=(
                "The measurement the judge temperature policy rests on (#633). Each borderline dim (stored score "
                "inside its scale, or a recorded repeat or second judge disagreed; selection=all for every scored "
                "dim) is judged `repeats` times at DEFAULT_JUDGE_TEMPERATURE and `repeats` times with no temperature "
                "sent, from the evidence its judge first read, with the prompt the run recorded. Returns, per "
                "dimension and side by side, the case count, the mean and largest score variance across repeats, the "
                "unstable cases, and exact agreement and kappa read by judge_self_agreement; comparable=false says "
                "when the judge's client did not send the temperature a side names. Every call is priced and "
                "admitted against the host's out-of-run cap before the first is sent, and ledgered under purpose "
                "judge, in the job. Nothing is written to the results: the job's record keeps every answer, and "
                "job_poll returns the comparison once it completes. judge_temperature_estimate prices it first."
            ),
        ),
        Action(
            name="judge_temperature_estimate",
            summary="Price a judge temperature comparison against the host's out-of-run cap, without spending.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeTemperatureParams,
            result=JudgeTemperatureEstimate,
            handler=_judge_temperature_estimate,
            render=JudgeTemperatureEstimate.render,
            example={"run_id": run_id, "repeats": 5},
            detail="The comparison's own collection, selection and admission, so would_start is its answer.",
        ),
        Action(
            name="analyses_list",
            summary="List a campaign's stored analyses.",
            workflow=ANALYSE,
            permission="read",
            params=AnalysesListParams,
            result=AnalysisListing,
            handler=_analyses_list,
            render=render.render_model,
            example={"campaign_id": campaign_id},
            detail=(
                "Each analysis says what wrote it (basis): doc, for one the report writer wrote, with its report "
                "document's id (report_read reads it, any version by report_doc_id); or memo or plan, for one a retired "
                "writer wrote (the memo writer or the report planner), which report_read renders code-only with one "
                "line to regenerate it. needs_regeneration says when an analysis no longer reads, and why. Paged: each "
                "call reads limit analyses (100 unless named), archived ones included, and returns next, the cursor for "
                "the page after; call again with cursor=next until next is None to read every analysis."
            ),
        ),
        Action(
            name="insights_list",
            summary="List the scope's insights — the durable claims analyses minted — newest first.",
            workflow=ANALYSE,
            permission="read",
            params=InsightsListParams,
            result=InsightListing,
            handler=_insights_list,
            render=render.render_model,
            example={"campaign_filter": campaign_id},
            detail=(
                "Each insight with where it stands: live (fed to every later analysis of its subject as prior "
                "context), retracted (the analysis that minted it is archived) or orphaned (that analysis was "
                "deleted). Both filters match ids exactly; one that matches nothing lists nothing. Paged: each call "
                "reads limit insights (100 unless named) and returns next, the cursor for the page after; call again "
                "with cursor=next, and the same filters, until next is None to read every insight."
            ),
        ),
        Action(
            name="insight_get",
            summary="Read one insight in full: its statement, evidence runs, provenance and standing.",
            workflow=ANALYSE,
            permission="read",
            params=InsightParams,
            result=InsightDetail,
            handler=_insight_get,
            render=render.render_model,
            example={"insight_id": insight_id},
        ),
        Action(
            name="analyses_undescribable",
            summary="List the scope's analyses holding an arm whose levels this build cannot describe.",
            workflow=ANALYSE,
            permission="read",
            params=AnalysesUndescribableParams,
            result=UndescribableArmsListing,
            handler=_analyses_undescribable,
            render=render.render_model,
            example={},
            detail=(
                "Looks at every analysis of the scope, archived ones included, and lists each one holding such an arm, "
                "with how many of its arms carry levels_unavailable and why. Most useful after an identity "
                "version bump, when arms stamped before it can no longer be described."
            ),
        ),
        Action(
            name="report_read",
            summary="Read a campaign's report — its analysis, else its evidence alone — as Markdown, JSON or HTML.",
            workflow=ANALYSE,
            permission="read",
            params=ReportReadParams,
            result=ReportDocument,
            handler=_report_read,
            render=render.render_report,
            example={"campaign_id": campaign_id, "format": "markdown"},
            detail=(
                "Each aspect's trials section lists its failed and lost trials, one row each naming its stored result "
                "(read it with result_get), then its passed trials. trials='all' adds each failed or lost trial's full "
                "record (what it asked, what the judge saw and said, and why): most of a large campaign's page, so "
                "read it when you need the records, or read one trial with result_get. analysis_basis says what wrote "
                "the analysis: doc (the report writer, which analysis_generate runs), whose page is the one its stored "
                "report document draws and whose document is doc (report-doc/1 JSON, figures by key); or memo or plan "
                "(an older analysis a retired writer wrote), read code-only. A retired writer's analysis, or a "
                "document this version no longer reads, is never refused: the page is the code-only page with one line "
                "to regenerate it, which needs_regeneration repeats. report_doc_id reads "
                "one stored report "
                "document, any version; include_sessions=true with format json adds its transcripts "
                "(report_doc.sessions), for an audit. static=true makes the html page one a host can serve "
                "under a policy that runs and loads nothing: no script, no link, every chart its table."
            ),
        ),
        Action(
            name="analyst_gaps_list",
            summary="List the capability gaps analysts noted, and code's notices, grouped and ranked as issue text.",
            workflow=ANALYSE,
            permission="read",
            params=AnalystGapsListParams,
            result=GapDigest,
            handler=_analyst_gaps_list,
            render=GapDigest.render,
            example={"since": "2026-10-28T00:00:00Z"},
            detail=(
                "Every capability_gap call an analyst or editor made (missing: a capability no tool gave; suspect: a "
                "result that looked wrong, with the keys and calls that reproduce it), and code's notices from report "
                "writes (suspect: an analyst tool whose own code broke on a call, or an internal id code printed on a "
                "stored page; unresolved_key: a figure key that sent a draft back; editor_score: a rubric item scored 0 "
                "or 1). Gaps group by kind and need, the need compared with its case, spacing, punctuation, the ids the "
                "engine mints and the figure keys it names set aside, and no model reads them. Groups rank suspect "
                "first, then those a must_fix finding is about (a gap touching a claim it names), then the rest; "
                "within each, the larger count, then the later last seen. Each group carries a title and a body to "
                "file as an issue, with its evidence and never the caller's identity, every @ kept from mentioning "
                "anyone; the needs are what a model wrote, so read them before filing on a public tracker. At most "
                "1,000 gaps a digest: a window holding more is refused, naming a later since. Stores and posts nothing."
            ),
        ),
        Action(
            name="bars_propose",
            summary="Propose bars from a single-cell baseline campaign's or a schedule's measured incumbent; registers "
            "nothing.",
            workflow=ANALYSE,
            permission="read",
            params=BarsProposeParams,
            result=BarProposals,
            handler=_bars_propose,
            render=bar_proposals_text,
            example={"campaign_id": campaign_id},
            detail=(
                "Measures the baseline campaign's one cell and proposes a bar on each host-declared measure with a "
                "better end and on each judged dimension (marked judged, on the dimension's 1-5 or pass/fail scale), "
                "seeded from the incumbent's measured interval. A proposal nothing could fail is flagged "
                "vacuous with why; every reading nothing could be proposed on is named with why. Nothing is "
                "registered: a person adopts a bar by writing it into the host's registrations. A campaign of more "
                "than one cell is refused, since which arm is the incumbent is a person's choice. Name schedule "
                "instead of campaign_id to seed bars that gate that schedule: its latest window of completed runs is "
                "read on its frozen cases, each result its own case, as its bars are read, and the proposals go under "
                "the behaviour its bars name; a window of more than one arm is refused the same way."
            ),
        ),
        Action(
            name="writer_template_create",
            summary="Write a report writer template, its scoring rubric seeded from the editor rubric this build ships.",
            workflow=ANALYSE,
            permission="write",
            params=WriterTemplateCreateParams,
            result=TemplateLine,
            handler=_writer_template_create,
            render=render.render_model,
            example={
                "template_name": "report writer",
                "intent": "Measure whether a change to the report writer writes better reports.",
            },
            detail=(
                "A report writer campaign measures the analyst that writes a campaign's report: its skill, its "
                "reasoning effort, its revisions or its model. The template is the writer kind, a name and an intent, "
                "and its scoring rubric: the seven items of the editor rubric this build ships, copied in now, so "
                "every campaign on the template is scored on what that rubric stated when it was written. Mint cases "
                "into it with writer_case_mint, then run_launch it over the held-out set to decide a change. Refused "
                "on a host that does not launch the report writer kind, and for a name the scope already holds. "
                "Calls no model."
            ),
        ),
        Action(
            name="writer_case_mint",
            summary="Freeze a campaign's report evidence into a writer case, listed in its side's dev or held-out set.",
            workflow=ANALYSE,
            permission="write",
            params=WriterCaseMintParams,
            result=MintedWriterCase,
            handler=_writer_case_mint,
            render=render.render_model,
            idempotent=True,
            example={"template_id": writer_template_id, "campaign_id": campaign_id, "withhold": ["kairo-round2.md"]},
            detail=(
                "A writer case is one report snapshot, frozen from a campaign or a stored analysis now, or named by a "
                "snapshot already frozen, with the exemplar notes its analyst is never given. Name exactly one source. "
                "Each withheld note must be a note of the skill this build ships, checked before anything is frozen. "
                "The case joins one side of the split: a group already placed keeps its side, and a new group's side "
                "is read from the digest of its name against held_out_fraction, so related campaigns named in one "
                "group never sit on both sides. The case is listed in its side's set as that set's next version. One "
                "source is one case: minting it again returns the stored case, and a mint that differs (the evidence "
                "moved, or other notes withheld) is refused; retire the old case with writer_case_archive and mint "
                "again. Calls no model."
            ),
        ),
        Action(
            name="writer_promotion",
            summary="Read whether a report writer campaign's candidate arm should replace its control.",
            workflow=ANALYSE,
            permission="read",
            params=WriterPromotionParams,
            result=WriterPromotion,
            handler=_writer_promotion,
            render=render.render_model,
            example={
                "campaign_id": campaign_id,
                "candidate": "edited skill",
                "pairwise_job": "action:0193a1b2-pairwise",
            },
            detail=(
                "Reads one primary reading, the pairwise pass's preference (report_writer.preferred, from the "
                "completed writer_pairwise job named as pairwise_job), and gates the candidate's other corrected "
                "verdicts on regression only. Promote when the primary reads improved, no other reading regressed "
                "and every guardrail is held. Keep when the primary or any other reading regressed, too few cases "
                "included, or a guardrail is breached. Undecided otherwise, naming the primary's reason (not "
                "separated, too few cases, void, not read), and undecided never promotes. The primary is void when "
                "the judge's order consistency is below 0.7. It reports the reading over the pairs whose pages were "
                "both finished beside the primary, and for a primary that does not separate, the held-out cases that "
                "would settle it. It also names the levers the candidate changed, the held-out "
                "cases read, both arms' costs and the skill this build ships with its ledger entry. Refused for arms "
                "scored by different judges or rubrics, a campaign run over anything but held-out writer cases, and "
                "a pairwise job that is not a completed pass over this campaign's candidate, control and judge. "
                "Records nothing: a person records the call with campaign_record."
            ),
        ),
        Action(
            name="writer_pairwise",
            summary="Ask the scoring judge which page is better, candidate or control, for each case, as a job.",
            workflow=ANALYSE,
            permission="spend",
            params=WriterPairwiseParams,
            result=JobsStarted,
            handler=_writer_pairwise,
            long_running=True,
            happy_path=_writer_pairwise_path,
            example={"campaign_id": campaign_id, "candidate": "edited skill"},
            detail=(
                "Pairs the candidate's results with the control's by case and repeat, and shows the scoring judge each "
                "pair's two stored pages, nothing re-rendered, once with each first. A side that stored no page loses "
                "its pair, and both missing is a tie. Each case's share of the preference the candidate won is read "
                "against the control's on report_writer.preferred, by the bounded test every rate contrast reads, "
                "over every pair and over the pairs whose pages were both finished. Order consistency, the lean to "
                "the first page and the can't-tell count say how far the judge can be trusted on it. Every call is "
                "priced and admitted against the host's out-of-run cap before the first is sent, and ledgered under "
                "purpose judge. Refused in the call, with nothing spent, for arms scored by different judges or "
                "rubrics, a judge of a writer's family, or a cap that cannot cover the calls. job_poll returns the "
                "report once the job completes; writer_promotion reads it as its primary reading."
            ),
        ),
        Action(
            name="judge_template_create",
            summary="Write a judge template: the judge kind and an intent, which judge cases are frozen into.",
            workflow=ANALYSE,
            permission="write",
            params=JudgeTemplateCreateParams,
            result=TemplateLine,
            handler=_judge_template_create,
            render=render.render_model,
            example={
                "template_name": "faithfulness judge",
                "intent": "Score how faithfully an extraction reproduces its invoice.",
            },
            detail=(
                "A judge campaign's template is the package's, not the host's: the judge kind, a name and an intent, "
                "and nothing else — its cases carry everything a trial reads. Freeze cases into it with "
                "judge_cases_freeze, then run_launch it. Refused on a host that does not launch the judge kind, and "
                "for a name the scope already holds. Calls no model."
            ),
        ),
        Action(
            name="judge_cases_freeze",
            summary="Freeze stored judged outputs, their criteria and their labels into cases of a judge template.",
            workflow=ANALYSE,
            permission="write",
            params=JudgeCasesFreezeParams,
            result=JudgeCaseFreezeReport,
            handler=_judge_cases_freeze,
            render=render.render_model,
            example={"template_id": "tmpl-judge", "judged_run_ids": [run_id], "into_case_set": "faithfulness"},
            detail=(
                "A judge campaign measures a judge configuration as its subject, and its cases are never generated: "
                "each is one stored output and the criterion it was judged on, with the evidence its judge read "
                "rebuilt from what its run recorded and the person ratings given on it as labels. One case per judged "
                "dim of each result; a result whose run did not record its judging, or whose template was edited "
                "since, is skipped with why. With into_case_set, the next version of that set lists exactly these cases. "
                "A case added to a template that already holds cases is a case of the template's next revision, which "
                "carries the earlier cases: the result's template_id is the one to launch and to freeze into next, and "
                "runs of the two revisions never pool. "
                "Then run_launch the judge template, one arm per judge (its model, and its overlays config_ids and "
                "temperature); the trials call only the judge. A criterion config_ids leaves out is asked with the "
                "scope's active judge config, as any judged run asks it, and 'builtin' in place of a config's id asks "
                "the engine's built-in prompt; the launch and launch_estimate say in their notices which prompt asks "
                "each criterion. Calls no model."
            ),
        ),
        Action(
            name="judge_cases_list",
            summary="List a judge template's stored cases: each id, criterion, expected verdict and whether it is live.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeCasesListParams,
            result=JudgeCaseListing,
            handler=_judge_cases_list,
            render=render.render_model,
            example={"template_id": "tmpl-judge"},
            detail=(
                "Every case stored under the judge template, in stored order, retired ones included and marked: the "
                "ids a case_set_mint over all of them lists. An authored case shows its author and expected verdict; "
                "a case frozen from a result or a label shows how many labels it carries. A case this build cannot "
                "read is listed apart, since this is where it is found. A case's name is stored with it but not listed "
                "here; cases_rename changes it. Calls no model and writes nothing."
            ),
        ),
        Action(
            name="cases_rename",
            summary="Rename a stored case: the name the report calls it by, and nothing else about it.",
            workflow=CURATE,
            permission="write",
            params=CasesRenameParams,
            result=CaseRenamed,
            handler=_cases_rename,
            render=render.render_model,
            example={"test_case_id": "case-1", "case_name": "double-charge"},
            detail=(
                "A case's name is in no digest and no identity key, so the case keeps its id, its content and every "
                "result measured against it, and the next report calls it by the new name. A seeded case keeps its "
                "seed record, and one seeded before seeds recorded a name takes its old name as that record (read "
                "off the host's seed corpus), so drift finds it as before. Refused: a name the report would not print "
                "(spaces, a bare number, a generated id, over 40 characters), a name another case of its template or "
                "of a case set listing it carries, and an unknown case. Calls no model."
            ),
        ),
        Action(
            name=JUDGE_CASE_AUTHOR_ACTION,
            summary="Write a judge case by hand: an output, the rubric dimension it is judged on, and its verdict.",
            workflow=ANALYSE,
            permission="write",
            params=JudgeCaseAuthorParams,
            result=JudgeCaseFreezeReport,
            handler=_judge_case_author,
            render=render.render_model,
            example={
                "template_id": "tmpl-judge",
                "criterion_template_id": "tmpl-extraction",
                "criterion": "extraction.faithful",
                "output": '{"invoice_date": "2026-01-03"}',
                "case_material": "Invoice doc-42\ninvoice_date: 2026-03-01",
                "expected": "fail",
                "note": "the date is day-month swapped",
            },
            detail=(
                "Seeds the calibration cases no run stored: a hard negative that must fail a dimension, or an output "
                "that looks wrong and must pass it. The dimension is named by the subject template whose rubric words "
                "it, and the judge reads the case as it reads a stored result (that template's intent unless scenario "
                "is given, the case material, the output). The verdict is 'pass'/'fail' (or 1/0) on a pass/fail "
                "dimension and 1-5 on an ordinal one; a verdict the scale cannot hold is refused, naming both. The "
                "verdict is the case's one label, a person's, so a judge campaign's agreement and a judge profile "
                "read it as a person's: its author is person, and omitting person means the caller authors it as "
                "itself. The host must vouch that the caller authors for that person, or the call is refused and "
                "nothing is written. The case is stored under "
                "the host's name for that person and records the caller that relayed it. Authoring the same case "
                "again names the stored one. A new case written into a template that already holds cases is a case "
                "of the template's next revision, which carries the earlier cases: the result's template_id is the one "
                "to launch and to author the next case into, and runs of the two revisions never pool. It mints no "
                "case set: case_set_mint lists the cases a launch runs. Calls no model."
            ),
        ),
        Action(
            name="judge_profiles_record",
            summary="Store what a judge campaign measured each judge to be, per criterion, for other campaigns to read.",
            workflow=ANALYSE,
            permission="write",
            params=JudgeProfilesRecordParams,
            result=JudgeProfileRecording,
            handler=_judge_profiles_record,
            render=render.render_model,
            example={"judge_run_ids": [run_id]},
            detail=(
                "Reads the judge campaign's finished runs (judge_run_ids, every arm) as judge_kind_readings does, and "
                "stores one profile per judge (model, prompt config, temperature) and criterion: agreement with the "
                "labels, self-agreement, parse validity, the cases and runs measured on and when. Replaces the stored "
                "profile of the same judge and criterion. A judge whose served model or temperature was not recorded "
                "is skipped with why. Any campaign that judge scores then reads its evidence tier from the profile "
                "where its own evidence decides none, and says so. Calls no model."
            ),
        ),
        Action(
            name="judge_profiles_list",
            summary="List the stored judge profiles: each judge and criterion measured, on what, when, and its tier.",
            workflow=ANALYSE,
            permission="read",
            params=JudgeProfilesListParams,
            result=JudgeProfileListing,
            handler=_judge_profiles_list,
            render=render.render_model,
            example={},
            detail=(
                "A profile is read only for the very judge it measured: a changed model, prompt config or temperature, "
                "or a reworded criterion, is another judge whose profile does not exist."
            ),
        ),
        Action(
            name="scope_pivot",
            summary="Aggregate one measure over the scope's observations by two coordinates, cell by cell.",
            workflow=ANALYSE,
            permission="read",
            params=ScopePivotParams,
            result=PivotTable,
            handler=_scope_pivot,
            render=pivot_text,
            example={"row_factor": "template_id", "column_factor": "model", "metric": "cost_usd"},
            detail=(
                "Every cell carries its denominators (observations and cases) and its spread, and the table names "
                "what it left out and which runs measured less than they promised. A ranking pooled over the rows "
                "that most rows contradict is flagged. A judged measure over several subjects is refused unless "
                "subject_filter names one."
                " A scope whose runs hold more results than the read tier aggregates in one call is refused, naming its"
                " budget, unless subject_filter narrows it to runs that fit: an aggregate is never paged. A narrowed"
                " answer reads only that subject's runs, and its narrowed_read_disclosure says what it did not count."
            ),
        ),
        Action(
            name="runs_compare",
            summary="Compare one run's arm against another's: pass^k, mean composite, their deltas and the test.",
            workflow=ANALYSE,
            permission="read",
            params=RunsCompareParams,
            result=RunsCompared,
            handler=_runs_compare,
            render=runs_compared_text,
            example={"baseline_run_id": run_id, "candidate_run_id": "0193a1b2-run-b"},
            detail=(
                "pass^k is read on both arms at the shallower arm's depth, over the cases each averaged there, and "
                "names what its attempts were held to — goal checks, a judge's criteria at the threshold, or both. "
                "The composite is tested paired over the cases both runs scored, else unpaired, and the answer says "
                "which; where no case carries a composite in both, no test ran and it says why. A miss reads not "
                "significant, "
                "never no difference. Composites of two different subjects are not compared. Each run that "
                "delivered less than its matrix carries its sentence, and the answer says when the two were "
                "measured over spans that do not overlap or recorded different cassette modes. A run not in the "
                "caller's scope is not found."
            ),
        ),
        Action(
            name="runs_bisect",
            summary="Split the versioned inputs of two runs into those that differ, agree and cannot be decided.",
            workflow=ANALYSE,
            permission="read",
            params=RunsBisectParams,
            result=RunsBisected,
            handler=_runs_bisect,
            render=runs_bisected_text,
            example={"baseline_run_id": run_id, "candidate_run_id": "0193a1b2-run-b"},
            detail=(
                "The what-changed question behind a history step: every input the host declares as sweepable, each "
                "with both runs' values. An input one run or both recorded nothing for is undecided, never the same. "
                "Each run that delivered less than its matrix carries its sentence, and the answer says when the two "
                "were measured over spans that do not overlap. A run not in the caller's scope is not found."
            ),
        ),
        Action(
            name="scope_out_of_run_spend",
            summary=(
                "List what the engine spent outside any run — case generations, rubric proposals and analysis "
                "generations — with totals."
            ),
            workflow=ANALYSE,
            permission="read",
            params=ScopeOutOfRunSpendParams,
            result=OutOfRunSpendReport,
            handler=_scope_out_of_run_spend,
            render=out_of_run_spend_text,
            example={"purpose_filter": "variation"},
            detail=(
                "Read off the out-of-run ledger, one row per call, returned or raised: the spend no run's results "
                "carry, since a launch's case generation runs before its runs exist and an analysis after they end. Totals overall, per purpose and "
                "per launch; a call that reported no cost, or raised, is counted as unpriced and left out of the sum, "
                "which is then a floor. Narrow by purpose_filter, launch_group_filter (the launch_group_id a launch's runs "
                "carry) or template_filter. "
                "Spends nothing."
            ),
        ),
        Action(
            name="scope_history",
            summary="Series one measure over time for each contestant in the scope, flagging regressions.",
            workflow=ANALYSE,
            permission="read",
            params=ScopeHistoryParams,
            result=HistoryResult,
            handler=_scope_history,
            render=history_text,
            example={"metric": "cost_usd", "min_relative_change": 0.1},
            detail=(
                "A contestant is one resolved configuration within a subject, so a step is a re-run of the same "
                "thing. Each step against the previous point carries a verdict and the test it rests on; a step "
                "where the suite changed is marked so a new denominator does not read as a regression. A step that "
                "misses significance reads not_separated, never no change; only an equivalence test against the "
                "measure's declared materiality threshold reads equivalent."
                " A scope whose runs hold more results than the read tier aggregates in one call is refused, naming its"
                " budget, unless subject_filter narrows it to runs that fit: an aggregate is never paged. A narrowed"
                " answer reads only that subject's runs, and its narrowed_read_disclosure says what it did not count."
            ),
        ),
        Action(
            name="scope_frontier",
            summary="Rank each subject's variants on quality, cost and latency, and name the cheapest that clears a bar.",
            workflow=ANALYSE,
            permission="read",
            params=ScopeFrontierParams,
            result=FrontierResult,
            handler=_scope_frontier,
            render=frontier_text,
            example={"bar": 0.8},
            detail=(
                "A point is one variant of a subject: pass^k with its interval, mean composite, production-replicating "
                "cost and latency, each over its own count. A point is dominated only when another is shown better on "
                "every axis it measured. With a bar, a variant clears it only when its whole pass^k interval is at or "
                "above it, and the verdict names the cheapest that cleared, beside every rival it was not shown cheaper "
                "than. The arms of one compare share a subject, so its models rank on one frontier. Spends nothing."
                " A scope whose runs hold more results than the read tier aggregates in one call is refused, naming its"
                " budget, unless subject_filter narrows it to runs that fit: an aggregate is never paged. A narrowed"
                " answer reads only that subject's runs, and its narrowed_read_disclosure says what it did not count."
            ),
        ),
        Action(
            name="scope_export",
            summary="Export the scope's observations as flat rows, CSV or JSON, for analysis elsewhere.",
            workflow=ANALYSE,
            permission="read",
            params=ScopeExportParams,
            result=ScoreExport,
            handler=_scope_export,
            render=render.render_export,
            example={"export_format": "csv", "export_run_ids": [run_id]},
            detail=(
                "One row per observation, every lever and host measure its own column. CSV holds the rows alone, "
                "so the result says beside it how many observations were left out and why; JSON carries both. "
                f"A scope whose runs hold more than {EXPORT_PAGE_RESULTS} results is exported in pages of whole runs, "
                "oldest first, and a run past it in pages of its cases: page names what a page holds, and its text "
                "the call that reads the next (export_after_run_id, and export_after_case_id inside a run). Named runs "
                "past the ceiling page as the scope does, the pages holding the named runs alone and the next call "
                "naming them again; one named run past the ceiling is paged by its cases."
            ),
        ),
        Action(
            name="campaign_export",
            summary="Export a campaign's stored documents, its host's profile and a manifest: what a writer case is "
            "minted from.",
            workflow=ANALYSE,
            permission="read",
            params=CampaignExportParams,
            result=CampaignExport,
            handler=_campaign_export,
            render=render.render_campaign_export,
            example={"campaign_id": campaign_id},
            detail=(
                "Read-only. The documents are the campaign's closure, each verbatim as stored, in (doc_type, id) "
                "order: the documents its stored links reach, every insight on its subject, and the launches and "
                "judge profiles naming its runs. The profile is the host's declarations with host_declarations_digest "
                "and built_by; the manifest names what reasoned on the campaign, counts every document type and lists "
                "the links the scope does not hold. A closure past one page is paged by whole documents, each page "
                "under its page.byte_ceiling bytes of them and carrying the profile and manifest whole: its text "
                "names the call that reads the next (export_after_doc_type with export_after_document_id). Pages are not a "
                "snapshot: when a page's manifest.closure_keys_digest is not the first page's, the campaign moved "
                "between calls, so read it again from the first page. A page call reads the closure's links and its own "
                "page's documents, never the whole closure, so a page holds at most the host's ceiling "
                "(OpsHost.campaign_export_max_bytes) of them, and one document past it is refused, naming its size: "
                "export that campaign once, with python -m threetears.evals.harness export. Write the "
                "pages' documents, joined, as documents.json, the profile as profile.json and the manifest as "
                "manifest.json, and mint a held-out writer case from them with python -m threetears.evals.harness "
                "mint."
            ),
        ),
        Action(
            name="run_archive",
            summary="Archive a run (or restore it): out of every cohort, nothing destroyed.",
            workflow=CURATE,
            permission="write",
            params=RunArchiveParams,
            result=RunLine,
            handler=_run_archive,
            render=render.render_model,
            example={"run_id": run_id, "archived": True},
        ),
        Action(
            name="run_label",
            summary="Name a run with labels (or clear them): runs_list lists runs by one, no key moves.",
            workflow=CURATE,
            permission="write",
            params=RunLabelParams,
            result=RunLine,
            handler=_run_label,
            render=render.render_model,
            example={"run_id": run_id, "run_labels": ["baseline"]},
        ),
        Action(
            name="campaign_archive",
            summary="Archive a campaign (or restore it): out of listings, nothing destroyed.",
            workflow=CURATE,
            permission="write",
            params=CampaignArchiveParams,
            result=CampaignLine,
            handler=_campaign_archive,
            render=render.render_model,
            example={"campaign_id": campaign_id, "archived": True},
        ),
        Action(
            name="result_regrade",
            summary="Grade one stored result again from its trace: report every verdict that moves, store on apply.",
            workflow=CURATE,
            permission="write",
            params=ResultRegradeParams,
            result=Regrade,
            handler=_result_regrade,
            render=render.render_model,
            example={"result_id": "result-1", "apply": False},
            detail=(
                "Check dims (goal checks) are re-graded from what the cell stored (its call ledger, end state and "
                "world events) through the function the cell was graded with; an outcome it cannot re-grade from "
                "what was stored is kept as stored, with why. Judged dims whose judging failed are named, never "
                "asked: asking a judge spends, so applying while any is named is refused, and the host asks them "
                "through regrade. Without apply nothing is written; with it the moved check verdicts are stored, "
                "refused if the result changed since it was read. A run still being written is refused. "
                "claims_definition=current reports, first, each claim criterion the cell was graded under another "
                "definition than today's (completed, a step lost, or lost whole), with its recorded and today's "
                "fingerprints and its price ceiling: the most grading it again can cost, priced per step under its "
                "repair budget as the judge phase prices a criterion, the web step on the windows the cell stored, "
                "since a re-grade under today's definition searches nothing (claims_redefined); and apart, each the "
                "cell lost under today's definition, with what it lost and the loss (claims_lost), graded again under "
                "the same definition, priced the same way. It reads the run's recorded judge and "
                "spends nothing; a criterion whose stored evidence or documents today's definition cannot grade from "
                "is refused by name. Applying it is result_regrade_claims, under a max_regrade_cost_usd cap."
            ),
        ),
        Action(
            name="result_regrade_claims",
            summary="Grade one stored result's claim criteria again under today's definition, under a cap, as a job.",
            workflow=CURATE,
            permission="spend",
            params=ResultRegradeClaimsParams,
            result=JobsStarted,
            handler=_result_regrade_claims,
            long_running=True,
            happy_path=_regrade_claims_path,
            example={"result_id": "result-1", "max_regrade_cost_usd": 2.0},
            detail=(
                "Price it first with result_regrade (claims_definition=current): each criterion the cell was graded "
                "under another definition than today's, its two fingerprints and its price ceiling, the most grading "
                "it again can cost, and each it lost under today's definition, with its loss and its ceiling, with "
                "nothing spent. This admits the re-grade on that price, both lists together: refused in the call, "
                "with nothing spent or written, when max_regrade_cost_usd is above the host's run cost ceiling, the "
                "ceilings together pass it or one cannot be priced, there is nothing to grade again, or a criterion "
                "cannot be graded from what its cell stored. It touches the claim criteria alone: the result's check "
                "and judged dims are left as stored, a failed judged dim included (re-judge it apart). The job grades "
                "each criterion again whole from what its cell stored, on the run's recorded judge, each held to its "
                "own ceiling: a call that would take it past is refused and the criterion lost as hold_exceeded. It "
                "searches nothing: a criterion with a web budget re-reads, under today's prompts, the web checks the "
                "cell stored, and a claim it nominates that no stored check is of reads skipped_cap with "
                "web_unstored, counted under web_skipped and apart as web_unstored. Its web readings so rest on the "
                "original run's searches and windows, cut for the wording then, a known input difference: they pool "
                "with other re-graded cells, never with cells that searched live (web_stored marks the tally, and the "
                "definitions coordinate reads it). Its new grade, tally and fingerprint replace the "
                "old; the old fingerprint and tally are kept on the result's claim_regrades and the old grade on its "
                "trace (claim_grades_replaced), never read as current, never pooled. job_poll's result, once the job "
                "completes, is the Regrade, its claim_cost_usd what the re-grade actually cost, paid on top of the "
                "cell's own. A second call finds nothing to grade again, unless the re-grade lost a criterion or a "
                "step of it (a provider error, a reply cut short, a hold its calls outgrew): a second call grades "
                "that again. A run pools again with runs graded under today's definition once every cell holding the "
                "criterion is graded again; one graded in part is a cell of its own. One re-grade of a result applies "
                "at a time, in any process: the job holds the result's re-grade guard from before its first read until "
                "it ends, and a job started while another re-grade of the result applies (this action's, a direct "
                "regrade or rejudge_result) fails by name, naming the guard, before any call or write: poll that one "
                "with job_poll, then start this again if a criterion is still lost."
            ),
        ),
        Action(
            name="run_remeasure",
            summary="Read one stored run's host measures again under the host's current definitions: report, or store.",
            workflow=CURATE,
            permission="write",
            params=RunRemeasureParams,
            result=Remeasure,
            handler=_run_remeasure,
            render=render.render_model,
            example={"run_id": run_id, "store": False},
            detail=(
                "For a run whose host measures were read under another definition than the host's current one, or "
                "that recorded none. The host's reader (HostProfile.measure_rereader) reads each stored result "
                "again from what its cell stored; no model is called and nothing is guessed. A stored value the "
                "reader does not answer, a host with no reader, or a moved measure that shaped the run refuses it "
                "before anything is written. A cell whose claims were counted under a cut the host no longer "
                "declares current (HostProfile.claim_cuts) is cut again through HostProfile.claim_recut and counted "
                "again from its stored grade, or the run is refused naming both cuts; a cell stored before cuts were "
                "recorded has its cut recorded from its trace. With store, each result keeps the value it held, the "
                "run is marked re-measured and pools with the runs of the current definitions."
            ),
        ),
        Action(
            name="runs_attest",
            summary="State one coordinate of stored runs that they did not record: their measure definitions or served model.",
            workflow=CURATE,
            permission="write",
            params=RunsAttestParams,
            result=Attested,
            handler=_runs_attest,
            render=render.render_model,
            example={
                "run_ids": [run_id],
                "coordinate": "measure_definition",
                "attestation_note": "made after the last definition change",
            },
            detail=(
                "An upgrade step for runs stored before a coordinate was recorded, never something a run launched "
                "now needs. A run whose results hold a host measure and that recorded no measure definitions, and a "
                "run whose candidate responses named no model, each pools and is compared with nothing, in pass^k "
                "and in a campaign's cells, since nothing says what it was read under or what answered it. The "
                "host's statement is recorded as one, alike for either coordinate: who stated it (the caller), when "
                "and what, on each run (measure_attestation, served_model_attestation), and the run then pools only "
                "with runs that match. measure_definition: pass measure_definitions, or omit it for the host's "
                "current ones; no result is touched. served_model: pass served_model; it is recorded on the run "
                "with the results whose candidate usage rows named no model, and those rows are read through it; "
                "no row is rewritten, and a run none of whose candidate rows is silent is refused. Takes many "
                "runs in one call. Stating the same value twice changes nothing; a run that already records the "
                "coordinate (its launch's, a re-measure's, a response's, another statement's) is refused, and "
                "nothing is written."
            ),
        ),
        Action(
            name="result_rate",
            summary="Rate one judged dimension of one result, as an agent — kept beside people's ratings, never pooled.",
            workflow=CURATE,
            permission="write",
            params=ResultRateParams,
            result=ResultRated,
            handler=_result_rate,
            render=render.render_model,
            example={"result_id": "result-1", "rubric_dim": "chat.tone", "score": 4, "rating_reason": "warm, on point"},
            detail=(
                "Recorded as the caller's identity with rater_kind agent, fixed here: an agent rating through a tool "
                "is another model's opinion, so it is listed beside people's ratings and never enters the judge's "
                "agreement with people. A second rating of the same dimension of the same result replaces the first. "
                "A person's rating the caller relays for them goes through result_rate_person."
            ),
        ),
        Action(
            name=RESULT_RATE_PERSON_ACTION,
            summary="Record a person's rating of one judged dimension, relayed by a caller the host attests for them.",
            workflow=CURATE,
            permission="write",
            params=ResultRatePersonParams,
            result=ResultRated,
            handler=_result_rate_person,
            render=render.render_model,
            example={
                "result_id": "result-1",
                "rubric_dim": "chat.tone",
                "score": 2,
                "rating_reason": "flat, misses the ask",
                "person": "ana@example.com",
                "rating_source": "blind_read:2026-10-17",
                "rated_at": "2026-10-17T14:30:00+00:00",
            },
            detail=(
                "Recorded with rater_kind person, under the host's name for the person, so it counts in the judge's "
                "agreement with people and is a label for judge cases of its output. The stored rating names the "
                "source and the caller that relayed it. It replaces the person's rating of the same dimension of the "
                "same result, and the result says what it replaced; with rated_at, one they gave later stands, and "
                "the call is refused (conflict, 409). The host decides whether this caller "
                "relays this person's ratings; without its word the call is refused (refused, 403) and nothing is "
                "written. An agent's own opinion goes through result_rate."
            ),
        ),
        *blind_read_actions(CURATE),
        *label_queue_actions(CURATE),
        *claim_read_actions(CURATE),
        Action(
            name="analysis_archive",
            summary="Archive a stored analysis (or restore it): marked, its insights retracted, nothing destroyed.",
            workflow=CURATE,
            permission="write",
            params=AnalysisArchiveParams,
            result=AnalysisLine,
            handler=_analysis_archive,
            render=render.render_model,
            example={"analysis_id": analysis_id, "archived": True, "archive_reason": "superseded"},
        ),
        Action(
            name="writer_case_archive",
            summary="Retire a writer case (or restore it): no launch runs it again, nothing destroyed.",
            workflow=CURATE,
            permission="write",
            params=WriterCaseArchiveParams,
            result=WriterCaseState,
            handler=_writer_case_archive,
            render=render.render_model,
            idempotent=True,
            example={
                "writer_case_id": writer_case_id,
                "archived": True,
                "archive_reason": "its campaign was re-run",
            },
            detail=(
                "For a case whose campaign's evidence moved: retire it, then writer_case_mint the campaign again, and "
                "the new case joins its set's next version without the retired one. It stays readable for every run "
                "measured against it. A restore is refused when its source already has another live case."
            ),
        ),
        Action(
            name="run_delete",
            summary="Destroy a run, its results and its campaign memberships. Unrecoverable; archive instead.",
            workflow=CURATE,
            permission="destructive",
            params=RunDeleteParams,
            result=RunDeleted,
            handler=_run_delete,
            render=render.render_model,
            example={"run_id": run_id, "confirm": run_id},
            detail=(
                "Removes the run's results (each with its trace) and its campaign memberships, then the run; "
                "insights citing it and ratings of its results stay. A run this build cannot read (runs_unreadable "
                "lists them) is deleted from its stored row, removing the same: its results are found by the run id "
                "they carry, never read. A pending or running run is refused; one this build cannot read only while "
                "its stored lease has not lapsed, or when its lease cannot be read either, since a stranded one can "
                "never be settled but one another build may still hold must not be destroyed."
            ),
        ),
        Action(
            name="analysis_delete",
            summary="Destroy a stored analysis; the insights it minted remain. Unrecoverable; archive instead.",
            workflow=CURATE,
            permission="destructive",
            params=AnalysisDeleteParams,
            result=AnalysisDeleted,
            handler=_analysis_delete,
            render=render.render_model,
            example={"analysis_id": analysis_id, "confirm": analysis_id},
        ),
        Action(
            name="insight_delete",
            summary="Destroy one insight, so no later analysis reads it as prior context. Unrecoverable.",
            workflow=CURATE,
            permission="destructive",
            params=InsightDeleteParams,
            result=InsightDeleted,
            handler=_insight_delete,
            render=render.render_model,
            example={"insight_id": insight_id, "confirm": insight_id},
            detail=(
                "An insight has no archive: a wrong one keeps steering every later analysis of its subject until it "
                "is gone, so deleting it is the intended answer. To withdraw everything one analysis minted, "
                "archive the analysis instead (analysis_archive), which retracts its insights reversibly."
            ),
        ),
    )


def eval_catalogue(host_actions: tuple[Action, ...] = ()) -> ActionCatalogue:
    """The engine's catalogue, the analyst's actions after the engine's, and the host's own after both.

    The analyst's actions (:func:`~threetears.evals.actions.analyst.analyst_actions`) mount only on the analyst's
    tools (:func:`~threetears.evals.actions.analyst.analyst_tools`), never on :func:`standard_tools` or
    :func:`read_only_tools`, so the ``evals`` tool an MCP client sees is the engine's alone.

    :param host_actions: Actions the host contributes — its kinds' own, its curation — each named, classed and
        rendered like the engine's.
    :return: The catalogue.
    :raises ValueError: A host action takes a name the engine's catalogue already has.
    """
    return ActionCatalogue((*_engine_actions(), *analyst_actions())).extended(host_actions)


__all__ = ["ANALYSE", "CURATE", "DISCOVER", "RUN", "eval_catalogue"]
