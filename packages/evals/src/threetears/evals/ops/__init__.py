"""Typed operations over a host: what every surface — a CLI, an MCP tool, a REST route — calls.

Each operation takes the host and the scope and returns a typed value, so the surfaces above read one shape rather
than each re-typing an untyped ``dict``. Long or model-calling work follows **one job contract**: an operation that
starts it (:func:`run_launch`, :func:`sweep_launch`, :func:`analysis_generate`, :func:`judge_second`,
:func:`judge_drift_check`, :func:`judge_temperature`, a host's :func:`start_action_job`, or :func:`start_paid_call`
for one paid model call) prices and admits it in the call and returns a :class:`JobsStarted` naming one job per
piece of work, and :func:`job_poll` / :func:`job_cancel` take any job id one returned; :func:`await_job` awaits them
in the foreground instead. A job is the name of the durable record its work writes, so a job id stays answerable
across a restart. :func:`job_resume` takes an interrupted run's, sweep's or launch's job up again — lost, cancelled,
or stopped by a budget or an account — as the same job, a sweep's or launch's as a whole with its arm schedule kept,
refusing before anything is spent when any of its runs would measure otherwise now; a lost job is otherwise never
revived.

The operations are named as the actions over them are (``noun_verb``), so a name in the action
catalogue (:mod:`threetears.evals.actions`) is the operation it calls.

The read lenses — :func:`scope_pivot`, :func:`scope_history`, :func:`scope_export`, :func:`scope_frontier`,
:func:`runs_compare`, :func:`runs_bisect` and :func:`launch_estimate` — return their result models (the first four the
analysis package's own, re-exported here because they are what these operations hand back; the comparison its own
:class:`RunsCompared`, the two-run lens's answer with the disclosures every comparison carries, and the bisection
its own :class:`RunsBisected`, which versioned inputs differ between two runs, with the same disclosures; the
estimate its own :class:`LaunchEstimate`, priced by the launch's rule), with the text a surface shows for each (:func:`pivot_text`
and its siblings) beside them, so a command line and an agent read one rendering.
:class:`RegressionWatch` reads the history for a launching host as each run completes, and hands each
regression on the step into it to the host's :class:`RegressionSink` (a :class:`RegressionAlert` each).
A schedule (:func:`schedule_create`) is one launch a host's trigger re-runs unattended: the trigger calls
:meth:`ScheduleTicker.tick`, which decides and launches whatever is due, holds the day's cap, suspends a stuck schedule,
and hands every outcome other than completed to the host's :class:`ScheduleSink` (a :class:`ScheduleOutcome` each),
a completed run's bar verdicts among them (a :class:`ScheduleBarVerdict` each).
It launches through :func:`run_launch` unless it is built with another :class:`RunLauncher`.
:func:`spend_by_mode` totals a scope's recorded spend by the mode each launch stated.
:func:`scope_out_of_run_spend` reads the out-of-run ledger — the spend no run's results carry — into an
:class:`OutOfRunSpendReport` of its own, with :func:`out_of_run_spend_text` beside it.

The label queue is read by :func:`label_queue_list` (a :class:`LabelQueue` of :class:`LabelItem` each) and a person's
label of one item recorded by :func:`label_queue_rate` (a :class:`LabelRecorded`): what a host's own label routes call.

A stored case is renamed by :func:`case_rename` (a :class:`CaseRenamed`): its name and nothing else, so it keeps
its id and its history and the report calls it by the new name.

A run's results are read by :func:`results_list` — one light row per result, paged, so an operator can find
the cell that came out wrong — and :func:`result_get`, which reads one result back as stored with one part of its
trace: by default the output its kind stored and the roles' spend, and the judge's evidence or the spans by name.

A campaign's closure is exported by :func:`campaign_export` (a :class:`CampaignExport`): its documents as stored, the
host's profile declaration and a manifest, the three files a writer case is minted from.

**This module is the package's public root.** A host imports from here and from no module below it,
and only the names in ``__all__``.
"""

from __future__ import annotations

from threetears.evals.ops.analysis import (
    AnalysisDeleted,
    AnalysisGenerationEstimate,
    AnalysisBasis,
    AnalysisLine,
    AnalysisListing,
    BarProposals,
    CampaignChanges,
    CampaignDefinition,
    ArmDispositionLine,
    CampaignCallLine,
    CampaignLine,
    CampaignLineArm,
    CampaignLineCall,
    CampaignLineReport,
    ReportState,
    CampaignListing,
    InsightDeleted,
    InsightDetail,
    InsightLine,
    InsightListing,
    InsightStandingName,
    ProposedBar,
    ReportDocument,
    UndescribableArmsLine,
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
    report_read,
)
from threetears.evals.ops.campaign_closure import (
    CampaignExport,
    CampaignExportManifest,
    CampaignExportPage,
    KindDeclaration,
    ProfileDeclaration,
    SweepableDeclaration,
    UnresolvedLink,
    campaign_export,
)
from threetears.evals.ops.cases import CaseRenamed, case_rename
from threetears.evals.ops.host import ANALYSIS_PREPARATION_BUDGET_S, AnalysisGeneration, OpsHost
from threetears.evals.ops.analysis import ReportWriter
from threetears.evals.ops.report_writer.analyst import AnalystLimits
from threetears.evals.ops.report_writer.editor import EditorLimits
from threetears.evals.ops.report_writer.loop import TurnModel, WriterLimits
from threetears.evals.ops.report_writer.session import SessionLimits
from threetears.evals.ops.report_writer.tally import ReportBudget, WriterRole
from threetears.evals.ops.report_writer.writer_contract import (
    WRITER_KIND_CONTRACT,
    WRITER_KIND_MEASURES,
    WriterArm,
    WriterModelFactory,
)
from threetears.evals.ops.report_writer.writer_launch import ModelFamily
from threetears.evals.ops.jobs import (
    SecondJudgeRead,
    await_job,
    start_action_job,
    start_paid_call,
    JobHandle,
    JobKind,
    JobsStarted,
    JobState,
    JobStatus,
    job_cancel,
    job_poll,
    run_job_id,
)
from threetears.evals.ops.resume import job_resume
from threetears.evals.ops.sweeps import SweepArguments, SweepArm, SweepSettings, sweep_launch
from threetears.evals.analysis import (
    EXPORT_PAGE_RESULTS,
    FrontierResult,
    HistoryResult,
    JudgeTemperatureComparison,
    PivotTable,
    ScoreExport,
)
from threetears.evals.ops.lenses import (
    ArmEstimate,
    DetectableEffect,
    DetectableEffects,
    LaunchEstimate,
    history_launch_pricer,
    launch_estimate,
    RunsBisected,
    RunsCompared,
    runs_compare,
    scope_export,
    scope_frontier,
    scope_history,
    scope_pivot,
)
from threetears.evals.analysis.lens_text import frontier_text
from threetears.evals.analysis.out_of_run_spend import (
    OutOfRunSpendReport,
    out_of_run_spend_text,
    scope_out_of_run_spend,
)
from threetears.evals.kernel.list_pages import LIST_PAGE_MAX, LIST_PAGE_SIZE
from threetears.evals.kernel.numbers import format_number
from threetears.evals.ops.judge_cases import (
    JudgeCaseAuthor,
    JudgeCasesFreeze,
    JudgeTemplateCreate,
    judge_case_author,
    judge_cases_freeze,
    judge_template_create,
)
from threetears.evals.ops.judge_repeat_agreement import JudgeRepeatAgreement, PassFailSides, judge_repeat_agreement
from threetears.evals.ops.judge_profiles import (
    JudgeProfileEntry,
    JudgeProfileListing,
    JudgeProfileRecording,
    JudgeProfilesRecord,
    judge_profiles_list,
    judge_profiles_record,
)
from threetears.evals.ops.label_queue import LabelItem, LabelQueue, LabelRecorded, label_queue_list, label_queue_rate
from threetears.evals.ops.regressions import (
    RegressionAlert,
    RegressionSink,
    RegressionWatch,
    UncheckedMeasure,
    WatchReading,
)
from threetears.evals.ops.schedule_bars import ScheduleBarVerdict
from threetears.evals.ops.schedules import (
    ScheduleOutcome,
    ScheduleOutcomeKind,
    ScheduleSink,
    ScheduleTick,
    ScheduleTicker,
    SpendByMode,
    UnitsSpent,
    schedule_create,
    schedule_fires,
    schedule_pause,
    schedule_resume,
    schedule_run_now,
    schedule_update,
    schedules_list,
    spend_by_mode,
)
from threetears.evals.ops.results import (
    ResultDetail,
    ResultLine,
    ResultListing,
    ResultPart,
    TraceJudge,
    TraceRecord,
    TraceState,
    result_get,
    results_list,
)
from threetears.evals.ops.runs import (
    CaseSetLine,
    CaseSetListing,
    CaseSetMint,
    JudgeConfigLine,
    JudgeConfigListing,
    LaunchArguments,
    ResultRated,
    RunDeleted,
    RunLauncher,
    RunLine,
    RunListing,
    TemplateLine,
    TemplateListing,
    UnreadableRunLine,
    UnreadableRunsListing,
    judge_drift_check,
    judge_repeat,
    judge_repeat_estimate,
    judge_temperature,
    judge_temperature_estimate,
    judge_second,
    judge_second_estimate,
    result_rate,
    result_rate_person,
    run_label,
    run_delete,
    run_get,
    run_launch,
    runs_list,
    runs_unreadable,
    templates_list,
    case_set_mint,
    case_sets_list,
    judge_configs_list,
)
from threetears.evals.analysis.summary import EvalSummary, dollars_text

__all__ = [
    "CampaignExport",
    "CampaignExportManifest",
    "CampaignExportPage",
    "KindDeclaration",
    "ProfileDeclaration",
    "SweepableDeclaration",
    "UncheckedMeasure",
    "UnresolvedLink",
    "WatchReading",
    "campaign_export",
    "AnalystLimits",
    "EditorLimits",
    "SessionLimits",
    "ANALYSIS_PREPARATION_BUDGET_S",
    "EXPORT_PAGE_RESULTS",
    "await_job",
    "start_action_job",
    "start_paid_call",
    "SweepArguments",
    "SweepArm",
    "SweepSettings",
    "sweep_launch",
    "CaseRenamed",
    "CaseSetLine",
    "CaseSetListing",
    "CaseSetMint",
    "case_rename",
    "case_set_mint",
    "case_sets_list",
    "AnalysisDeleted",
    "AnalysisGenerationEstimate",
    "ArmEstimate",
    "AnalysisGeneration",
    "AnalysisBasis",
    "AnalysisLine",
    "AnalysisListing",
    "BarProposals",
    "CampaignChanges",
    "CampaignDefinition",
    "ArmDispositionLine",
    "CampaignCallLine",
    "CampaignLine",
    "CampaignLineArm",
    "CampaignLineCall",
    "CampaignLineReport",
    "ReportState",
    "CampaignListing",
    "DetectableEffect",
    "DetectableEffects",
    "EvalSummary",
    "FrontierResult",
    "JudgeTemperatureComparison",
    "HistoryResult",
    "InsightDeleted",
    "InsightDetail",
    "InsightLine",
    "InsightListing",
    "InsightStandingName",
    "JobHandle",
    "JobKind",
    "JobState",
    "JobStatus",
    "JobsStarted",
    "LaunchArguments",
    "LaunchEstimate",
    "OpsHost",
    "ReportBudget",
    "ReportWriter",
    "OutOfRunSpendReport",
    "PivotTable",
    "ProposedBar",
    "ReportDocument",
    "RegressionAlert",
    "RegressionSink",
    "RegressionWatch",
    "ScheduleBarVerdict",
    "ScheduleOutcome",
    "ScheduleOutcomeKind",
    "ScheduleSink",
    "ScheduleTick",
    "ScheduleTicker",
    "SpendByMode",
    "UnitsSpent",
    "schedule_create",
    "schedule_fires",
    "schedule_pause",
    "schedule_resume",
    "schedule_run_now",
    "schedule_update",
    "schedules_list",
    "spend_by_mode",
    "JudgeCaseAuthor",
    "JudgeCasesFreeze",
    "JudgeConfigLine",
    "JudgeConfigListing",
    "JudgeTemplateCreate",
    "LabelItem",
    "LabelQueue",
    "LabelRecorded",
    "JudgeProfileEntry",
    "JudgeProfileListing",
    "JudgeProfileRecording",
    "JudgeProfilesRecord",
    "JudgeRepeatAgreement",
    "PassFailSides",
    "ResultDetail",
    "ResultLine",
    "ResultListing",
    "ResultPart",
    "ResultRated",
    "RunDeleted",
    "RunLauncher",
    "RunLine",
    "RunListing",
    "UnreadableRunLine",
    "UnreadableRunsListing",
    "RunsBisected",
    "RunsCompared",
    "ScoreExport",
    "TemplateLine",
    "TemplateListing",
    "TraceJudge",
    "TraceRecord",
    "TraceState",
    "UndescribableArmsLine",
    "UndescribableArmsListing",
    "WriterLimits",
    "WRITER_KIND_CONTRACT",
    "WRITER_KIND_MEASURES",
    "analyses_list",
    "analyses_undescribable",
    "analysis_estimate",
    "analysis_generate",
    "bars_propose",
    "campaign_create",
    "campaign_disposition",
    "campaign_record",
    "campaign_runs_add",
    "campaign_runs_remove",
    "campaign_update",
    "campaigns_list",
    "LIST_PAGE_MAX",
    "LIST_PAGE_SIZE",
    "dollars_text",
    "format_number",
    "frontier_text",
    "insight_delete",
    "insight_get",
    "insights_list",
    "job_cancel",
    "job_resume",
    "judge_case_author",
    "judge_cases_freeze",
    "judge_configs_list",
    "judge_template_create",
    "judge_profiles_list",
    "judge_profiles_record",
    "label_queue_list",
    "label_queue_rate",
    "job_poll",
    "history_launch_pricer",
    "launch_estimate",
    "out_of_run_spend_text",
    "report_read",
    "result_get",
    "result_rate",
    "result_rate_person",
    "results_list",
    "run_label",
    "run_delete",
    "run_get",
    "run_job_id",
    "run_launch",
    "runs_compare",
    "runs_list",
    "runs_unreadable",
    "scope_export",
    "scope_frontier",
    "scope_history",
    "scope_out_of_run_spend",
    "scope_pivot",
    "templates_list",
    "judge_repeat",
    "judge_repeat_agreement",
    "judge_repeat_estimate",
    "judge_temperature",
    "judge_temperature_estimate",
    "SecondJudgeRead",
    "judge_drift_check",
    "judge_second",
    "judge_second_estimate",
    "ModelFamily",
    "TurnModel",
    "WriterArm",
    "WriterModelFactory",
    "WriterRole",
]
