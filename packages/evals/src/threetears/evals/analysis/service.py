"""The analysis service — generating, reading and curating a campaign's analyses and insights.

Every operation here is one a client of the packages needs to drive the analysis lens: generate
a campaign's analysis (the report writer's job, :func:`~threetears.evals.ops.analysis_generate`, ends it here) and
record how the attempt ended, read analyses and their attempts back,
re-assemble the bundle a generation read, read a stored analysis as its report, and read
the insight ledger. They are module functions whose dependencies are parameters, so a host calls them
with its own store and its own bindings; a host's service delegates to them.

**What arrives as an argument.** An operation that reads the host's vocabulary — assembling a
bundle or generating over one — takes the
:class:`~threetears.evals.kernel.host.EvalHost`: its storage, its profile, the client factory the
writer's clients are built from and the describer that says what a provider failure may keep. An operation
that reads documents alone takes storage, through :class:`AnalysisStore`, which a host's store
satisfies by having the methods; campaigns and runs are loaded through it, a missing one refused
with ``NotFoundError``.

**What stays with the host.** Admitting a generation against a job manager — one generation per
campaign at a time, the background task, the poll — is the run package's job manager, which
this package may not import, so that composition is the host's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol

from threetears.evals.analysis.bundle.assemble import CampaignReadStore, assemble_aspects, assemble_context_bundle
from threetears.evals.analysis.aspects import aspect_view
from threetears.evals.analysis.bundle.insights import superseding_insights
from threetears.evals.analysis.campaign_bundle import (
    CampaignBundle,
    build_campaign_bundle,
)
from threetears.evals.analysis.campaign_readings import campaign_readings
from threetears.evals.analysis.comparison_luck import luck_figured_once
from threetears.evals.analysis.evidence_moved import evidence_moved
from threetears.evals.analysis.planned_arms import awaited_arms_words
from threetears.evals.analysis.caveats import call_read, disposition_read
from threetears.evals.schema.reading_states import Maker
from threetears.evals.analysis.campaigns import campaign_arms_spelled
from threetears.evals.analysis.generation_tally import GenerationTally
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, BundleInspection
from threetears.evals.analysis.report import CampaignReport, Verdict
from threetears.evals.analysis.report.keys.names import input_check_name
from threetears.evals.analysis.report_input import DispositionRead
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.metrics import goal_check_measure
from threetears.evals.analysis.report.model import ReportBlock, TrialDetail
from threetears.evals.analysis.report.aspect.method import IN_THE_WRITTEN_REPORT
from threetears.evals.analysis.report.build import (
    analysis_campaign_bundle,
    analysis_writer,
    build_code_only_report_in_forms,
)
from threetears.evals.analysis.report.campaign.page import build_campaign_report_in_aspect_forms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.verdict import unfinished_line
from threetears.evals.analysis.report.words import (
    campaign_arm_tags,
    reader_arm_labels,
    reader_arms,
)
from threetears.evals.analysis.report.campaign.answer_blocks import NO_LONGER_READS, retired_generation
from threetears.evals.analysis.report.doc_page.store import StoredReportPage, read_report_doc
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.kernel.campaign import CampaignDeclaration, EvalAnalysisAttempt, EvalCampaign
from threetears.evals.kernel.campaign_writes import rewrite_campaign
from threetears.evals.kernel.declaration import (
    ArmDisposition,
    CampaignArm,
    CampaignCall,
    Disposition,
    OverriddenBar,
    resolve_control_arm,
)
from threetears.evals.kernel.errors import (
    ConflictError,
    EvalServiceError,
    JobFenced,
    NotFoundError,
    RefusedInput,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.refusals import job_refusal
from threetears.evals.schema.refusal import JobRefusal
from threetears.evals.kernel.job_leases import ANALYSIS_JOB, JobLeases, write_held_record
from threetears.evals.kernel.storage import JobRecordStore
from threetears.evals.schema.models import utc_now_iso
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.kernel.phase_log import phase_logged, took_in
from threetears.evals.schema.logs import get_logger
from threetears.evals.kernel.remedies import (
    FIND_ANALYSIS,
    FIND_CAMPAIGN,
    FIND_RUN,
)
from threetears.evals.analysis.style import declared_arm_names, printed_arm_labels

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.kernel.campaign import (
        AspectAnalysis,
        AttemptOutcome,
        EvalAnalysis,
        EvalInsight,
    )
    from threetears.evals.kernel.host.profile import HostProfile
    from threetears.evals.schema.models import EvalRun
    from threetears.evals.kernel.host.eval_host import EvalHost
    from concurrent.futures import Executor


log = get_logger(__name__)

#: How a generation attempt's ending write went: ``recorded``; ``fenced`` — refused, the stored attempt had already
#: ended (written lost by another process); ``unrecorded`` — the write failed, and was logged.
_AttemptRecorded = Literal["recorded", "fenced", "unrecorded"]

#: How many distinct scopes a refusal lists before summarising the rest.
#:
#: An insight's ``scope`` is free prose — a scope might read like "candidate
#: comparison, small case set, default judge" — so the
#: refusal is naming examples an operator can copy a substring out of, not
#: reproducing a vocabulary. Five is enough to show the shape.
_SCOPE_SAMPLE = 5


class AnalysisStore(CampaignReadStore, JobRecordStore, Protocol):
    """The storage calls the analysis service makes — its own, plus the bundle assembly's it hands the store to.

    It extends :class:`~threetears.evals.analysis.bundle.assemble.CampaignReadStore` rather than repeating it,
    because every function here that assembles a bundle passes this same store to
    :func:`~threetears.evals.analysis.bundle.assemble.assemble_context_bundle`, so a store satisfying this port
    has to satisfy that one. ``query_insights`` is declared again, wider: the ledger listing
    filters on the minting campaign as well as the subject, and the bundle's narrower call is one
    this signature accepts. A generation's attempt is written through the job record's read-modify-write
    (:class:`~threetears.evals.kernel.storage.JobRecordStore`), because a background generation's attempt is
    its job's record, carrying a lease another process may have found lapsed.

    Structural, so a host's own storage satisfies it by having the methods —
    :class:`~threetears.evals.kernel.storage.EvalStorage` does. Positional parameters are
    positional-only, which lets the port say ``scope_id`` while an implementation names the thing
    it partitions by.
    """

    def load_campaign(self, campaign_id: str, scope_id: str, /) -> EvalCampaign | None:
        """Load one campaign within a scope, or ``None`` when it does not resolve there."""
        ...

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        """Load one run within a scope, or ``None`` when it does not resolve there."""
        ...

    def save_analysis(self, analysis: EvalAnalysis, /) -> None:
        """Write a generated analysis; raises ``StorageError`` rather than returning a flag."""
        ...

    def load_analysis(self, analysis_id: str, scope_id: str, /) -> EvalAnalysis | None:
        """Load one analysis within a scope, or ``None`` when it does not resolve there."""
        ...

    def delete_analysis(self, analysis_id: str, scope_id: str, /) -> bool:
        """Delete one analysis — a generation withdrawing what it stored for an attempt written lost."""
        ...

    def delete_report_plan(self, plan_id: str, scope_id: str, /) -> bool:
        """Delete one report plan, the retired report planner's: an analysis's delete sweeping what it stored."""
        ...

    def list_analyses_by_campaign(self, campaign_id: str, scope_id: str, /) -> list[EvalAnalysis]:
        """Every analysis of one campaign, newest first."""
        ...

    def load_reported_analysis(self, campaign_id: str, scope_id: str, /) -> EvalAnalysis | None:
        """The campaign's newest analysis that is not archived — the one its page reports — read alone, never by
        loading the campaign's other analyses; ``None`` when it has none."""
        ...

    def list_analysis_attempts_by_campaign(self, campaign_id: str, scope_id: str, /) -> list[EvalAnalysisAttempt]:
        """Every generation attempt recorded against one campaign, newest first."""
        ...

    def save_insight(self, insight: EvalInsight, /) -> None:
        """Write an insight a generation minted; raises ``StorageError`` on failure."""
        ...

    def delete_insight(self, insight_id: str, scope_id: str, /) -> bool:
        """Delete one insight — a generation withdrawing one it minted for an attempt written lost."""
        ...

    def query_insights(
        self, scope_id: str, /, *, subject_id: str | None = None, source_campaign_id: str | None = None
    ) -> list[EvalInsight]:
        """Every insight in a scope, optionally narrowed by subject and by minting campaign, newest observation first."""
        ...

    def analysis_archived(self, analysis_id: str, scope_id: str, /) -> bool | None:
        """Whether one stored analysis is archived, or ``None`` when it no longer resolves — what a generation's
        insight write asks of each ledger insight's minting analysis."""
        ...


def describe_insight_id_filters(subject_id: str | None, source_campaign_id: str | None) -> str:
    """Name the id filters an insight read was narrowed by, for a caller-facing sentence.

    Two surfaces say this, for two different reasons — :func:`list_insights`' refusal says
    what had already narrowed the set before ``scope`` emptied it, and the MCP
    handler's empty read says what emptied it. Both need the identical phrase, and
    both spelled it themselves until a review pointed out that this was the one
    part of the ``insight_list`` contract NOT held together by the shared service
    method: adding a third id filter, or renaming either of these, would have
    named it on one surface and silently dropped it from the other, with no test
    comparing the two strings.

    :param subject_id: The subject filter, if the caller supplied one.
    :param source_campaign_id: The campaign filter, if the caller supplied one.
    :return: A comma-joined ``name=value`` phrase, or ``""`` when neither was supplied.
    """
    return ", ".join(
        part
        for part in (
            f"subject_id={subject_id!r}" if subject_id else "",
            f"source_campaign_id={source_campaign_id!r}" if source_campaign_id else "",
        )
        if part
    )


def _load_campaign(storage: AnalysisStore, campaign_id: str, scope_id: str) -> EvalCampaign:
    """Load a campaign within a scope, refusing an unknown id as the campaign family does.

    :raises NotFoundError: No campaign with that id in the scope.
    """
    campaign = storage.load_campaign(campaign_id, scope_id)
    if campaign is None:
        raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
    return campaign


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------


class AnalysisGenerationEstimate(EvalBaseModel):
    """What a generation would be held to before it starts: its bound, and whether it would start.

    ``analysis_estimate`` (:func:`~threetears.evals.ops.analysis_estimate`) answers it for the report writer, whose
    bound is the host's report budget.

    :ivar campaign_id: The campaign.
    :ivar generator_model: The model the generation would call, as the host's client resolved it.
    :ivar first_call_ceiling_usd: Always ``None`` for the report writer, whose every turn is priced against the budget
        when it exists (a turn's price depends on the conversation before it). The field stays for the shape a host
        reads; it leaves in a later minor.
    :ivar max_calls: The most turns the writer can send (``writer_turns`` of the host's limits, or the report budget's
        turn cap where that is fewer: the count ``Ceilings().writer_ceiling_s`` multiplies).
    :ivar cap_usd: The report budget's dollar cap. ``None`` when the report budget caps tokens and turns (``bound``
        says which), never read as $0.
    :ivar would_start: Whether the start's checks pass: the host's checks and whether the writer's turns can be
        bounded. It is no promise that a report is written: what it does not check is in ``unchecked``.
    :ivar refusal: Why it would not, when it would not.
    :ivar bound: The bound in words (the report budget, in dollars or in tokens and turns).
    :ivar unchecked: What the estimate does not check and the job checks before any call: the campaign's evidence,
        read when the job freezes it.
    """

    campaign_id: str
    generator_model: str
    first_call_ceiling_usd: float | None
    max_calls: int
    cap_usd: float | None
    would_start: bool
    refusal: str | None = None
    bound: str | None = None
    unchecked: str | None = None


def require_evidence(bundle: CampaignBundle, campaign_id: str, scope_id: str) -> None:
    """Refuse a campaign bundle that resolves no runs: there is nothing to analyse, report on or freeze.

    The zero-evidence case, distinct from the thin-but-real data a generation or a report degrades gracefully over:
    every attached run failed to resolve (destroyed outside the delete cascade), was archived, or none is attached
    yet. Refused rather than spent on, or frozen as a snapshot no figure could come from. The two empty causes are
    named separately: "archived them all" is a curation the operator can undo in one call, while "unresolved" is
    data that is gone, and one message for both would send them looking in the wrong place.

    :param bundle: The campaign's assembled bundle.
    :param campaign_id: The campaign, as the refusal names it.
    :param scope_id: The scope it was assembled in.
    :raises ValidationFailedError: The bundle holds no run: every one is archived, or none resolves.
    """
    if bundle.run_ids:
        return
    archived_run_ids = [run for aspect in bundle.aspects for run in aspect.archived_run_ids]
    unresolved_run_ids = [run for aspect in bundle.aspects for run in aspect.unresolved_run_ids]
    if archived_run_ids and not unresolved_run_ids:
        raise ValidationFailedError(
            f"campaign '{campaign_id}' has {len(archived_run_ids)} run(s) in scope "
            f"'{scope_id}' and every one is archived — nothing to analyse",
            remedy="un-archive a run (run_archive with archived=false) to include it",
        )
    raise ValidationFailedError(
        f"campaign '{campaign_id}' has no runs resolvable in scope '{scope_id}' — nothing to "
        f"analyse (unresolved run ids: {unresolved_run_ids or 'none attached'}"
        + (f"; archived and excluded: {len(archived_run_ids)}" if archived_run_ids else "")
        + ")",
        remedy=f"create a campaign over runs this scope holds ({FIND_RUN})",
    )


#: What a running attempt's ``generator_model`` reads while the host's default writer is not yet resolved: the attempt
#: is recorded before its job builds the client that names it (:func:`running_analysis_attempt`).
DEFAULT_WRITER_UNRESOLVED = "(the host's default writer, not yet resolved)"


def running_analysis_attempt(
    *,
    attempt_id: str,
    campaign_id: str,
    scope_id: str,
    model: str | None,
    prompt_id: str,
    started_at: str | None = None,
) -> EvalAnalysisAttempt:
    """The attempt a background generation writes as it starts: ``running``, nothing prepared or sent yet.

    Written before the generation's job starts — carrying the job's lease, which the caller stamps — so the job is
    answered from the store in every process from its first poll. It is written before the bundle is assembled or
    the client built, since assembling reads every member run's results and the start returns before that, so what
    only they can say is not on it yet: ``generator_model`` is the writer asked for, or
    :data:`DEFAULT_WRITER_UNRESOLVED` when none was named, and ``bundle_fingerprint`` is empty. The job writes the
    resolved writer over it once its client is built, and the writer and the bundle's fingerprint again as it ends
    (:func:`record_written_generation`); an attempt refused while it prepared keeps what was known.

    :param attempt_id: The attempt's id: the generation's, and its job's.
    :param campaign_id: The campaign to analyse.
    :param scope_id: The scope it lives in.
    :param model: The writer asked for, or ``None`` for the host's default.
    :param prompt_id: The registry key its prompt is resolved under.
    :param started_at: When it was started; now when omitted.
    :return: The attempt, ``running``.
    """
    return EvalAnalysisAttempt(
        id=attempt_id,
        scope_id=scope_id,
        campaign_id=campaign_id,
        outcome="running",
        analysis_id=None,
        error=None,
        generator_model=model or DEFAULT_WRITER_UNRESOLVED,
        prompt_id=prompt_id,
        bundle_fingerprint="",
        started_at=started_at or utc_now_iso(),
    )


def _still_held(storage: AnalysisStore, attempt_id: str, scope_id: str, leases: JobLeases | None) -> None:
    """Refuse to go on with a generation whose attempt record has ended under it, or whose lease this process let go.

    A generation run inline has no stored attempt until it ends, and is never refused here.

    :raises JobFenced: The stored attempt has ended, or ``leases`` let go of it.
    """
    if leases is not None and leases.fenced(attempt_id):
        raise JobFenced(
            f"analysis attempt '{attempt_id}': this process let go of its lease; the generation stores nothing more"
        )
    stored, _ = storage.load_job_record(EvalAnalysisAttempt, attempt_id, scope_id)
    if stored is not None and ANALYSIS_JOB.ended(stored):
        raise JobFenced(
            f"analysis attempt '{attempt_id}' reads {stored.outcome}"
            f"{' (lost)' if stored.lost is not None else ''}; the generation stores nothing more"
        )


async def _offloaded[**P](
    executor: Executor | None, fn: Callable[P, object], /, *args: P.args, **kwargs: P.kwargs
) -> bool:
    """Run a store write on ``executor``, waiting for it through a cancellation of the waiter.

    :param executor: The host's blocking executor.
    :param fn: The blocking write.
    :param *args: Its positional arguments.
    :param **kwargs: Its keyword arguments.
    :return: Whether a cancellation arrived while it ran — the caller delivers it once it has finished.
    :raises Exception: Whatever the write raised.
    """
    return (await _offloaded_result(executor, fn, *args, **kwargs))[1]


async def _offloaded_result[**P, T](
    executor: Executor | None, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> tuple[T, bool]:
    """:func:`_offloaded`, keeping what the write returned.

    :return: What ``fn`` returned, and whether a cancellation arrived while it ran.
    :raises Exception: Whatever the write raised.
    """
    work = asyncio.ensure_future(run_blocking(executor, fn, *args, **kwargs))
    try:
        cancelled = await wait_through_cancellation(work)
        return work.result(), cancelled
    finally:
        # it holds the write's error, which raises through this frame: let go, or error -> traceback -> this frame ->
        # future -> error is a cycle only a full collection frees, with every local of every frame in it
        del work


class WrittenAttempt(NamedTuple):
    """Who a report writer's generation is, as its attempt's ending records it: everything but how it ended.

    :ivar attempt_id: The attempt, its job's record.
    :ivar campaign_id: The campaign written about.
    :ivar scope_id: The scope it lives in.
    :ivar generator_model: The model the ``analyst`` client resolved.
    :ivar prompt_id: The analyst skill's digest, the generation's provenance.
    :ivar started_at: When the attempt was started.
    :ivar leases: The leases a background generation's attempt is held under.
    """

    attempt_id: str
    campaign_id: str
    scope_id: str
    generator_model: str
    prompt_id: str
    started_at: str
    leases: JobLeases | None


async def record_written_generation(
    host: EvalHost,
    attempt: WrittenAttempt,
    *,
    outcome: AttemptOutcome,
    tally: GenerationTally,
    bundle_fingerprint: str,
    error: str | None = None,
    refused_by: EvalServiceError | None = None,
    stored: tuple[EvalAnalysis, Sequence[EvalInsight]] | None = None,
) -> list[EvalInsight]:
    """End a report writer's generation (``analysis_generate``'s job): store the analysis it minted, then its ending.

    The commit for an analysis the job built from a stored report document. With ``stored``, the attempt must still be held: the analysis is written, then each insight (a
    restated claim written over the live insight that states it), then the attempt's ending ``stored``, last and
    conditionally, so a poll reading ``completed`` finds the ledger written; when that write finds the attempt already
    lost, what was stored is withdrawn. Without ``stored``, the attempt's ending is written alone, its tally kept.
    Every write runs on the host's blocking executor and is waited for through a cancellation, which is delivered once
    the ending is written.

    :param host: The host whose store holds the attempt, the analysis and the insights.
    :param attempt: Who the generation is.
    :param outcome: How it ended: ``stored`` with ``stored``, any other ending without.
    :param tally: What it sent and spent, as the attempt keeps it (its turns as calls, its unpriced turns as
        unpriced calls).
    :param bundle_fingerprint: The fingerprint of the bundle it was written over; empty when nothing was frozen.
    :param error: Why it ended, for any ending but ``stored``.
    :param refused_by: The engine refusal it ended on, kept on the attempt as data.
    :param stored: The analysis and the insights it minted, for a ``stored`` ending.
    :return: The insights written (after the ledger's restatements); empty without ``stored``.
    :raises JobFenced: The attempt was written lost, or this process let go of its lease, before the analysis was
        stored, or before its ending was written (what it stored is then withdrawn).
    :raises StorageError: The analysis or an insight could not be stored; the attempt is recorded ``failed`` for the
        first, and ``stored`` with its ledger incomplete for the second.
    """
    storage, executor = host.storage, host.blocking_executor

    async def recorded(
        ending: AttemptOutcome,
        *,
        why: str | None = error,
        refusal: EvalServiceError | None = refused_by,
        analysis_id: str | None = None,
    ) -> tuple[_AttemptRecorded, bool]:
        return await _offloaded_result(
            executor,
            _record_analysis_attempt,
            storage,
            campaign_id=attempt.campaign_id,
            scope_id=attempt.scope_id,
            outcome=ending,
            tally=tally,
            generator_model=attempt.generator_model,
            prompt_id=attempt.prompt_id,
            bundle_fingerprint=bundle_fingerprint,
            started_at=attempt.started_at,
            error=why,
            analysis_id=analysis_id,
            attempt_id=attempt.attempt_id,
            leases=attempt.leases,
            refusal=None if refusal is None else job_refusal(refusal),
        )

    if stored is None:
        _, cancelled = await recorded(outcome)
        if cancelled:
            raise asyncio.CancelledError
        return []
    analysis, minted = stored
    await _offloaded(executor, _still_held, storage, attempt.attempt_id, attempt.scope_id, attempt.leases)
    try:
        cancelled = await _offloaded(executor, storage.save_analysis, analysis)
    except StorageError as e:
        unstored = StorageError(
            f"failed to persist the analysis '{analysis.id}' linking report document '{analysis.report_doc_id}' for "
            f"campaign '{attempt.campaign_id}' (the report is stored, and its turns were already paid for)"
        )
        await recorded("failed", why=f"the analysis could not be stored: {e}", refusal=unstored)
        raise unstored from e
    insights, cancelled = await _commit_insights_then_ending(
        storage,
        executor,
        analysis=analysis,
        minted=minted,
        attempt_id=attempt.attempt_id,
        scope_id=attempt.scope_id,
        record_stored=lambda: recorded("stored", why=None, refusal=None, analysis_id=analysis.id),
        left_behind=f"analysis '{analysis.id}'",
        cancelled=cancelled,
    )
    if cancelled:
        raise asyncio.CancelledError
    return insights


async def _commit_insights_then_ending(
    storage: AnalysisStore,
    executor: Executor | None,
    *,
    analysis: EvalAnalysis,
    minted: Sequence[EvalInsight],
    attempt_id: str,
    scope_id: str,
    record_stored: Callable[[], Awaitable[tuple[_AttemptRecorded, bool]]],
    left_behind: str,
    cancelled: bool,
) -> tuple[list[EvalInsight], bool]:
    """Write a stored analysis's insights, then its attempt's ending ``stored``, withdrawing both when it is fenced.

    The commit a generation makes once its analysis is stored (:func:`record_written_generation`). A restated claim
    replaces the live insight that states it rather than adding a row beside it, so regenerating over the same
    evidence leaves the ledger its size; the ledger is read now, not at assembly, since the ledger the bundle read is
    capped and another generation may have written since. The attempt is recorded ``stored`` only once the insights
    are written (or have failed to be), so a poll reading ``completed`` finds the ledger written. **The attempt's
    ending is the commit**: when its conditional write finds the attempt already ended (written lost by another
    process), what was stored is withdrawn (:func:`_withdraw_generation`), so a lost attempt never keeps an analysis.

    :param storage: Where the insights and the attempt are written.
    :param executor: The host's blocking executor, which every write runs on.
    :param analysis: The analysis, already stored.
    :param minted: The insights it minted, before the ledger's restatements.
    :param attempt_id: Its attempt.
    :param scope_id: The scope they live in.
    :param record_stored: Writes the attempt's ending ``stored``: whether it landed, and whether a cancellation arrived.
    :param left_behind: What a withdrawal that fails part-way may leave stored, as its fence names it.
    :param cancelled: Whether a cancellation arrived while the analysis was stored, delivered by the caller.
    :return: The insights written (the ledger's restatements applied), and whether a cancellation arrived.
    :raises JobFenced: The ending found the attempt written lost; what was stored is withdrawn, or the fence says what
        is left to remove by hand.
    :raises StorageError: An insight, or the ledger's read, failed; the attempt is recorded ``stored`` all the same,
        since its analysis is.
    """
    written: list[list[EvalInsight]] = []
    # The ledger rows the new insights are written over, as they stood — what a withdrawal puts back.
    overwritten: dict[str, EvalInsight] = {}
    stored_insights: list[EvalInsight] = []

    def supersede() -> None:
        ledger = storage.query_insights(scope_id, subject_id=analysis.subject_id)
        superseding = superseding_insights(
            list(minted), ledger, lambda source: storage.analysis_archived(source, scope_id)
        )
        prior = {insight.id: insight for insight in ledger}
        overwritten.update({insight.id: prior[insight.id] for insight in superseding if insight.id in prior})
        written.append(superseding)

    unfinished: StorageError | None = None
    try:
        try:
            cancelled = await _offloaded(executor, supersede) or cancelled
        except StorageError as e:
            raise StorageError(
                f"failed to read the insight ledger before writing analysis '{analysis.id}''s insights — the "
                "analysis itself was stored, but none of its insights were"
            ) from e
        for insight in written[0]:
            try:
                cancelled = await _offloaded(executor, storage.save_insight, insight) or cancelled
            except StorageError as e:
                raise StorageError(
                    f"failed to persist insight '{insight.id}' from analysis '{analysis.id}' — the analysis "
                    "itself was stored, but its insight ledger is incomplete"
                ) from e
            stored_insights.append(insight)
    except StorageError as e:
        unfinished = e
    ending, cancelled_now = await record_stored()
    cancelled = cancelled_now or cancelled
    if ending == "fenced":
        lost = f"analysis attempt '{attempt_id}' was written lost by another process before its ending was recorded"
        try:
            await _offloaded(
                executor, _withdraw_generation, storage, analysis, stored_insights, overwritten, scope_id=scope_id
            )
        # prawduct:ok-broad-except — a store's write raises its own types; re-raised as the fence, naming it
        except Exception as unwithdrawn:
            log.exception(
                "eval.generate_analysis analysis %s was stored for an attempt written lost, and withdrawing it failed "
                "part-way — delete it and restore its insights by hand: insights=%s",
                analysis.id,
                [insight.id for insight in stored_insights],
            )
            raise JobFenced(
                f"{lost}, and withdrawing what it stored failed part-way ({type(unwithdrawn).__name__}: "
                f"{unwithdrawn}): {left_behind} may still be stored — delete whatever of it is, and put back or delete insights "
                f"{[insight.id for insight in stored_insights]} by hand"
            ) from unwithdrawn
        raise JobFenced(f"{lost}; analysis '{analysis.id}' and its insights were withdrawn")
    if unfinished is not None:
        raise unfinished
    return written[0] if written else [], cancelled


def _record_analysis_attempt(
    storage: AnalysisStore,
    *,
    campaign_id: str,
    scope_id: str,
    outcome: AttemptOutcome,
    tally: GenerationTally,
    generator_model: str,
    prompt_id: str,
    bundle_fingerprint: str,
    started_at: str,
    error: str | None,
    analysis_id: str | None,
    attempt_id: str,
    leases: JobLeases | None,
    refusal: JobRefusal | None = None,
) -> _AttemptRecorded:
    """Store how one generation attempt ended, from the tally the writer kept.

    A write that fails is logged at ERROR with the whole record and NOT raised: this runs on the
    way out of every ending, including a failure the caller must still be shown, and a second
    exception here would replace the one that says what went wrong. Written over the attempt's stored
    ``running`` record when there is one, keeping its lease fields, and never over one that has ended: an
    attempt another process wrote lost keeps that ending, and this one is logged and dropped.

    :param storage: Where the attempt record is written.
    :param campaign_id: The campaign the generation was over.
    :param scope_id: The scope the campaign lives in, where the record is written.
    :param outcome: How it ended.
    :param tally: What the writer sent, spent and was refused.
    :param generator_model: The model the writer's client was built for.
    :param prompt_id: The registry key the prompt was resolved under.
    :param bundle_fingerprint: The fingerprint of the bundle it ran over.
    :param started_at: When the generation was started.
    :param error: What the caller was told ended it; None when it was stored.
    :param analysis_id: The analysis it stored; None unless it was.
    :param attempt_id: The attempt's id, minted when the generation was prepared — a background
        generation's job id, so its poller can find this record once the job is gone.
    :param leases: The leases the attempt is held under; once they let go of it, this ending is refused.
    :param refusal: The engine refusal the attempt ended on, as data; None for any other ending.
    :return: ``recorded``; ``fenced`` when the stored attempt had already ended — written lost — so this ending was
        refused; ``unrecorded`` when the write failed (logged).
    """
    attempt = EvalAnalysisAttempt(
        id=attempt_id,
        scope_id=scope_id,
        campaign_id=campaign_id,
        outcome=outcome,
        analysis_id=analysis_id,
        generator_model=generator_model,
        reported_models=tally.reported_models,
        prompt_id=prompt_id,
        prompt_version=tally.prompt_version,
        bundle_fingerprint=bundle_fingerprint,
        calls=tally.calls,
        unpriced_calls=tally.unpriced_calls,
        token_cost=tally.token_cost,
        refusals=tally.refusals,
        error=error,
        started_at=started_at,
        refusal=refusal,
    )
    try:
        write_held_record(storage, ANALYSIS_JOB, attempt, leases=leases)
    except JobFenced as fenced:
        log.warning(
            "eval.generate_analysis attempt %s campaign=%s outcome=%s NOT recorded: %s",
            attempt_id,
            campaign_id,
            outcome,
            fenced,
        )
        return "fenced"
    except StorageError, ConflictError:
        # Log only: the failed write IS the attempt record's own write, already retried by write_held_record, so no
        # record is left to carry the error — and writing the attempt lost instead would contradict an analysis it
        # may have stored. The whole record is in this line, so what the generation spent can be recovered from it.
        log.exception(
            "eval.generate_analysis attempt record NOT stored campaign=%s outcome=%s calls=%d cost=$%.4f model=%s — %s",
            campaign_id,
            outcome,
            attempt.calls,
            attempt.token_cost,
            generator_model,
            attempt.model_dump_json(),
        )
        return "unrecorded"
    return "recorded"


def _withdraw_generation(
    storage: AnalysisStore,
    analysis: EvalAnalysis,
    insights: list[EvalInsight],
    overwritten: dict[str, EvalInsight],
    *,
    scope_id: str,
) -> None:
    """Undo what a generation stored when its attempt turned out lost before its ending was recorded.

    Each insight it wrote is put back as the ledger held it (a restatement written over a live insight) or
    deleted (a new one); then the analysis is deleted, and its plan, so the lost attempt is left with nothing it did
    not record.
    Blocking. A withdrawal that fails part-way raises what the store raised; the caller raises the fence that made
    it necessary, saying the withdrawal failed and what is left to remove by hand, rather than that it happened.

    :param storage: Where the analysis and the insights were written.
    :param analysis: The analysis stored.
    :param insights: The insights written, in order.
    :param overwritten: The ledger rows those insights were written over, by id, as they stood.
    :param scope_id: The scope they live in.
    :raises Exception: Whatever the store raised, part-way.
    """
    for insight in insights:
        if (prior := overwritten.get(insight.id)) is not None:
            storage.save_insight(prior)
        else:
            storage.delete_insight(insight.id, scope_id)
    storage.delete_analysis(analysis.id, scope_id)
    if analysis.report_plan_id is not None:
        storage.delete_report_plan(analysis.report_plan_id, scope_id)
    log.warning(
        "eval.generate_analysis analysis %s withdrawn: its attempt was written lost before its ending was recorded "
        "(%d insight(s) put back or deleted)",
        analysis.id,
        len(insights),
    )


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def get_analysis(storage: AnalysisStore, analysis_id: str, scope_id: str) -> EvalAnalysis:
    """Load a stored analysis by id.

    :param storage: Where analyses are read.
    :param analysis_id: The analysis to load.
    :param scope_id: The scope it lives in.
    :return: The analysis.
    :raises NotFoundError: No analysis with that id in the scope.
    """
    analysis = storage.load_analysis(analysis_id, scope_id)
    if analysis is None:
        raise NotFoundError("analysis", analysis_id, remedy=FIND_ANALYSIS)
    return analysis


# ---------------------------------------------------------------------------
# Bundle inspection — the free read of the input a paid generation reads.
#
# The bundle is where the deterministic judgements live: which subtraction is
# unsound, which swing the containment default withholds, which divergences the
# cap dropped, what the campaign's design actually derived to. All of it used to
# reach a reader only if the writer chose to write it into prose, which made a
# rule the writer could ignore out of a rule that was moved out of the prompt
# precisely so it could not be. Both entry points below RE-ASSEMBLE rather than
# read a stored copy: the bundle's fingerprint is the invariant the prompt-tuning
# A/B loop rests on, and a second persisted copy is a second thing to keep true.
# ---------------------------------------------------------------------------


def _assembled_campaign_bundle(
    campaign: EvalCampaign, *, storage: EvalStorage, profile: HostProfile, insights_as_of: str | None = None
) -> CampaignBundle:
    """Assemble every aspect's bundle, the campaign's arms and code's readings into the campaign bundle. Blocking.

    Logs one ``eval.read_tier lens=assemble_context_bundle`` line per assembly
    (:func:`~threetears.evals.kernel.phase_log.phase_logged`). The results' read as readings
    (:meth:`~threetears.evals.kernel.storage.EvalStorage.iter_result_readings`) charges its store calls to
    ``store_ms`` and its rebuilding of results to ``hydrate_ms``, and fills ``path`` and ``store_calls``; ``fold_ms``
    is the rest, the assembly's other store reads (runs, the kept trials, insights) included, and ``render_ms`` is
    empty, since nothing renders here. ``runs_in`` is the runs the aspects' bundles summarise and ``results_in`` the
    results those runs produced.

    :param campaign: The campaign.
    :param storage: Where its runs, results and insights are read, and its arms addressed.
    :param profile: The host's vocabulary.
    :param insights_as_of: The insight ledger's cutoff, or None for now.
    :return: The campaign bundle.
    """
    with phase_logged("assemble_context_bundle", scope_id=campaign.scope_id, campaign_id=campaign.id):
        # Every aspect at once: an arm set up again is read as one family over every aspect it holds.
        bundles = assemble_aspects(campaign, storage=storage, profile=profile, insights_as_of=insights_as_of)
        arms, spellings = campaign_arms_spelled(storage, campaign, profile=profile)
        readings = campaign_readings(campaign, {bundle.aspect: bundle for bundle in bundles}, arms=arms)
        # A run belongs to one aspect at most (the campaign refuses one held twice), so the aspects' counts add.
        summaries = [summary for bundle in bundles for summary in bundle.run_summaries]
        took_in(runs=len(summaries), results=sum(summary.n_results for summary in summaries))
        bundle = build_campaign_bundle(campaign, bundles, arms=arms, readings=readings, spellings=spellings)
        return _with_first_screen(bundle, campaign)


def _with_first_screen(bundle: CampaignBundle, campaign: EvalCampaign) -> CampaignBundle:
    """The bundle holding its caveat list and its first screen, read off the report input it builds, with the
    campaign's call as of now: what the code page reads, so both pages print one value. A campaign with no arm yet
    has no report input, and no first screen."""
    if not bundle.arms and not any(aspect.variant_index for aspect in bundle.aspects):
        return bundle
    call = call_read(campaign.call, bundle) if campaign.call is not None else None
    built = report_input(bundle, call=call, dispositions=disposition_reads(campaign, bundle))
    return bundle.model_copy(update={"caveat_list": built.caveat_list, "first_screen": built.first_screen})


def disposition_reads(campaign: EvalCampaign, bundle: CampaignBundle) -> list[DispositionRead]:
    """Each disposition the campaign holds, in the order recorded, read against ``bundle``
    (:func:`~threetears.evals.analysis.caveats.disposition_read`)."""
    return [disposition_read(disposition, bundle) for disposition in campaign.dispositions]


def assemble_campaign_bundle(host: EvalHost, campaign_id: str, scope_id: str) -> CampaignBundle:
    """Assemble the campaign bundle a generation launched right now would read, without generating.

    Every aspect's evidence, the campaign's arms and floors, and code's readings across them — what the report
    writer's snapshot freezes. Costs nothing: storage reads and no model call. Not refused when it resolves no runs: an empty bundle is the
    answer, as :func:`inspect_campaign_bundle`'s is.

    :param host: The host: where the campaign's runs, results and insights are read, and its vocabulary.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :return: The campaign bundle.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    return _assembled_campaign_bundle(campaign, storage=host.storage, profile=host.profile)


def _inspected_aspect(
    campaign: EvalCampaign,
    aspect: str | None,
    *,
    storage: EvalStorage,
    profile: HostProfile,
    insights_as_of: str | None = None,
) -> AnalysisContextBundle:
    """One aspect's bundle as the campaign bundle holds it, its A/A checks included: an arm set up again is corrected as
    one family over every aspect it ran on, so on a campaign of several the aspect is assembled with the others
    (:func:`~threetears.evals.analysis.bundle.assemble.assemble_aspects`), never alone with its checks left out.

    :param campaign: The campaign.
    :param aspect: The aspect's label; None reads the campaign's only aspect.
    :param storage: Where its runs, results and insights are read.
    :param profile: The host's vocabulary.
    :param insights_as_of: The insight ledger's cutoff, or None for now.
    :return: The aspect's bundle.
    :raises RefusedInput: ``aspect`` is None and the campaign has several aspects, or it names none of them.
    """
    if len(campaign.aspects) <= 1:
        return assemble_context_bundle(
            campaign, aspect=aspect, storage=storage, profile=profile, insights_as_of=insights_as_of
        )
    label = aspect_view(campaign, aspect).aspect
    bundles = assemble_aspects(campaign, storage=storage, profile=profile, insights_as_of=insights_as_of)
    return next(bundle for bundle in bundles if bundle.aspect == label)


def inspect_campaign_bundle(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    aspect: str | None = None,
) -> BundleInspection:
    """Assemble one aspect's context bundle of a campaign and return it, without generating.

    The dry run: what a generation launched right now would read. This is the
    surface an operator checks a design against — ``set_campaign_control``
    designates a control, but whether the derivation produced a
    one-factor-at-a-time shape, and which lever each cell moved, was previously
    observable only by paying for a generation.

    Costs nothing: the assembler performs storage reads and no model call.

    :param host: The host: where the campaign's runs, results and insights are read, and the
        vocabulary the bundle is assembled in.
    :param campaign_id: The campaign to assemble for.
    :param scope_id: The scope the campaign and its member runs live in.
    :param aspect: The aspect whose bundle to assemble; None for a campaign of one aspect.
    :return: The assembled bundle with its freshly computed fingerprint. No
        generation is being spoken about, so nothing is compared against.
    :raises NotFoundError: No campaign with that id in the scope.
    :raises RefusedInput: ``aspect`` is None and the campaign has several aspects, or it names none of them.
    """
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    # Deliberately NOT refused when the bundle resolves no runs, unlike
    # a generation. There the refusal protects a paid call from an empty
    # bundle; here the empty bundle IS the answer — it names, in
    # unresolved_run_ids and archived_run_ids, which of the two causes emptied
    # it, and that is the diagnosis an operator whose generation just refused
    # came here to read.
    bundle = _inspected_aspect(campaign, aspect, storage=host.storage, profile=host.profile)
    return BundleInspection.over(bundle)


def inspect_analysis_bundle(
    host: EvalHost,
    analysis_id: str,
    scope_id: str,
    *,
    aspect: str | None = None,
) -> BundleInspection:
    """Re-assemble one aspect's context bundle a stored analysis was generated over.

    The post-hoc read: what that generation saw, so a defect in its output can
    be diagnosed against its input rather than inferred from its prose. Because
    the bundle is re-assembled rather than stored, the answer states whether it
    still reproduces the generation — the recorded
    ``generation.bundle_fingerprint`` against the one computed now. A mismatch
    is a fact, not a failure of the read, and is reported as such rather than
    being silently presented as the original. Prior insights are read as of the
    instant the generation's bundle was assembled (``generation.bundle_assembled_at``),
    so an insight minted afterwards — including the ones this analysis minted itself,
    and one another analysis minted while this generation's provider call ran — does
    not move it. **Three causes reach that mismatch, and the inspection's
    ``mismatch_cause`` names which:** the package's bundle SHAPE moved (the recorded
    ``bundle_schema_version`` differs), the host's declarations moved (the recorded
    ``host_declarations_digest`` differs), or neither did and the evidence moved (a member
    archived, results deleted, an insight the generation read since deleted or superseded, or
    the analysis that minted one archived — which retracts it from every re-assembly). The scope cannot be a fourth
    cause: an analysis lives in its campaign's scope, which is the only scope its member runs
    can live in, so the re-assembly reads exactly the partition the generation read.

    Costs nothing: storage reads and no model call.

    :param host: The host: where the analysis, its campaign's runs, results and insights are read,
        and the vocabulary the bundle is re-assembled in.
    :param analysis_id: The stored analysis to re-assemble the input of.
    :param scope_id: The scope the analysis, its campaign and the campaign's runs live in.
    :param aspect: The aspect whose bundle to re-assemble; None for an analysis of one aspect. The recorded
        fingerprint compared is that aspect's (``AspectAnalysis.bundle_fingerprint``).
    :return: The re-assembled bundle, the recorded fingerprint, and whether the two
        agree.
    :raises NotFoundError: No analysis with that id, or the campaign it names no
        longer exists in the scope.
    :raises RefusedInput: ``aspect`` is None and the analysis covers several aspects, or it names none of them.
    """
    storage = host.storage
    analysis = get_analysis(storage, analysis_id, scope_id)  # NotFoundError if absent
    campaign = _load_campaign(storage, analysis.campaign_id, scope_id)  # NotFoundError if the campaign was deleted
    # The ledger as it stood when the generation read it. Generation fingerprints its bundle
    # BEFORE saving the insights it mints, so reading today's ledger put this analysis's own
    # output into its re-assembled input and no analysis that minted an insight could ever
    # reproduce. An insight minted later — by this analysis or any other — is equally not
    # something that generation read, and that includes one minted during the provider call:
    # the cutoff is the instant stamped before assembly, never `generated_at`, which is
    # stamped after the call returns.
    held = _analysed_aspect(analysis, aspect)
    bundle = _inspected_aspect(
        campaign,
        held.label,
        storage=storage,
        profile=host.profile,
        insights_as_of=analysis.generation.bundle_assembled_at,
    )
    return BundleInspection.over(
        bundle,
        analysis_id=analysis.id,
        recorded_fingerprint=held.bundle_fingerprint,
        recorded_schema_version=analysis.generation.bundle_schema_version,
        recorded_host_declarations_digest=analysis.generation.host_declarations_digest,
    )


def _analysed_aspect(analysis: EvalAnalysis, label: str | None) -> AspectAnalysis:
    """The aspect of ``analysis`` named ``label``, or its only one when ``label`` is None.

    :raises RefusedInput: ``label`` is None and the analysis covers several aspects, or it names none of them.
    """
    labels = [aspect.label for aspect in analysis.aspects]
    if label is None:
        if len(analysis.aspects) == 1:
            return analysis.aspects[0]
        raise RefusedInput(
            f"analysis {analysis.id} covers {len(labels)} aspects, so which aspect's bundle to read is not implied",
            remedy=f"name the aspect: one of {labels}",
        )
    try:
        return analysis.aspect(label)
    except KeyError:
        raise RefusedInput(
            f"analysis {analysis.id} covers no aspect {label!r}", remedy=f"name one of its aspects: {labels}"
        ) from None


# ---------------------------------------------------------------------------
# The report — derived on every read, so a stored analysis stays pivotable
# ---------------------------------------------------------------------------


def _campaign_page(
    campaign: EvalCampaign,
    bundle: CampaignBundle,
    *,
    assembled_at: str,
    analysis: EvalAnalysis | None = None,
    fingerprints: Mapping[str, str] | None = None,
    trials: TrialDetail = "table",
    unread_analysis_id: str | None = None,
    unread_report_doc_id: str | None = None,
    unread_line: str = NO_LONGER_READS,
    folds_alone: bool = False,
    lead: Sequence[ReportBlock] | None = None,
    writer: str | None = None,
) -> CampaignReport:
    """Lay a campaign bundle out as code's page for the campaign: code's readings, where its report is, the call.

    Each aspect's fold is that aspect's code-only page over its bundle, its arms named by the campaign's labels, its
    methods naming the analysis's writer where one is given.

    :param campaign: The campaign, declaring what the bundle was assembled against.
    :param bundle: Its evidence: every aspect's bundle and code's readings across them.
    :param assembled_at: When the bundle was assembled (ISO-8601), which dates each aspect's page.
    :param analysis: The stored analysis the page is laid out for, whose writer the methods name and whose report
        document the first screen points at; None for a page no analysis is named on.
    :param fingerprints: Each aspect's bundle fingerprint in the current version, by label, where it was just checked
        against the bundle; an aspect not named is hashed.
    :param trials: How much of each failed or lost trial each fold lays out (:data:`TrialDetail`).
    :param unread_analysis_id: On a code-only page, the analysis this version no longer reads that it stands in for.
    :param unread_report_doc_id: On a code-only page, the report document read by its id that it stands in for.
    :param unread_line: What ``unread_analysis_id`` was, as the page's first screen says it: ``NO_LONGER_READS``, or
        the retired writer's line (:func:`~threetears.evals.analysis.report.campaign.answer_blocks.retired_generation`).
    :param folds_alone: Whether the folds will be laid out without the page's own blocks, as a report document's
        evidence record is, so each keeps what only those blocks would state (its judge's calibration line).
    :param lead: The page's answer where its caller states its own, in place of code's lead
        (:func:`~threetears.evals.analysis.report.campaign.page.build_campaign_report`, ``lead``); None for code's.
    :param writer: What the folds' methods name as the analysis where no stored analysis is given: a written
        report's evidence record names the report it sits in (``IN_THE_WRITTEN_REPORT``); None says none was written.
    :return: The page.
    """
    # Every arm by the name every page prints it by (a computed lever name capitalised, a given label as written):
    # the folds and the campaign's own readings alike, the readings the bundle froze left as read.
    # A computed name holding a cut level or a placeholder is read by the arm's tag here, at render time, so the folds
    # and the readings name it alike and its letter is its tag on every chart of the page.
    # One tag per arm across the code page, its aspects' pages and the report document's page: the campaign's arms in
    # its declared order first, as its report input lists them.
    tags = campaign_arm_tags(
        bundle.aspects,
        bundle.readings.control,
        arms=[arm.variant_key for arm in bundle.arms],
        label_of=bundle.label_of,
    )
    printed = reader_arm_labels(bundle, tags)
    readings = bundle.readings.relabelled(printed)
    labels = readings.arm_labels()
    declared = declared_arm_names(bundle.arms)
    writer = analysis_writer(analysis) if analysis is not None else writer
    checked = fingerprints or {}
    # Each aspect's graders' order, which its verdict line leads on the first of, as the campaign's lead does.
    orders = {
        aspect.label: aspect.design.measure_order if aspect.design is not None else [] for aspect in campaign.aspects
    }
    # Each aspect's forms, built once: its page reads them, and so does the campaign page's lead, which states that
    # page's verdict sentences. Each reads its measures at the campaign's set of them, the code page's readings too, so
    # a measure reads alike on every page of the campaign.
    forms = PageForms.of_aspects(bundle.aspects, readings)
    reports = {
        aspect.aspect: build_code_only_report_in_forms(
            aspect,
            assembled_at=assembled_at,
            campaign_name=campaign.name,
            arm_labels=labels,
            arm_tags=tags,
            arm_short_names=declared,
            writer=writer,
            bundle_fingerprint=checked.get(aspect.aspect),
            trials=trials,
            measure_order=orders.get(aspect.aspect, []),
            forms=forms[aspect.aspect],
        )
        for aspect in bundle.aspects
    }
    page = build_campaign_report_in_aspect_forms(
        campaign,
        readings,
        reports,
        call=campaign.call,
        unread_analysis_id=unread_analysis_id,
        unread_report_doc_id=unread_report_doc_id,
        unread_line=unread_line,
        arms=reader_arms(bundle, tags),
        lead=lead,
        folds_alone=folds_alone,
        aspect_forms=forms,
        dispositions={held.variant_key: disposition_read(held, bundle) for held in campaign.dispositions},
    )
    if analysis is None:
        return page
    return page.model_copy(update={"analysis_id": analysis.id})


def _declared(declared: CampaignDeclaration) -> dict[str, Any]:  # Any: the campaign's fields, by name
    """A declaration as the campaign's fields it sets."""
    return {
        "question": declared.question,
        "declared_at": declared.declared_at,
        "declared_by": declared.declared_by or "",
        "arms": list(declared.arms),
        "planned_arms": list(declared.planned_arms),
        "aspects": list(declared.aspects),
        "floors": list(declared.floors),
        "volume_per_month": declared.volume_per_month,
    }


def _with_declaration(campaign: EvalCampaign, declared: CampaignDeclaration) -> EvalCampaign:
    """The campaign as it was declared when a bundle was assembled, and the call recorded since."""
    return campaign.model_copy(update=_declared(declared))


@luck_figured_once()
def campaign_report(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    trials: TrialDetail = "table",
    lead: Sequence[ReportBlock] | None = None,
) -> CampaignReport:
    """The campaign's page — THE answer to "what is this campaign's report", for every caller and every campaign.

    **The rule.** The campaign's newest analysis that is not archived. When it has none — no generation has run, or
    every analysis it had was archived (an archive is the claim that an analysis was wrong, so it is not the campaign's
    report) — the campaign's evidence assembled now (``basis="code_only"``), which says that no analysis was written.
    A particular report document, any version, is read through :func:`report_doc_report`.

    **What the analysis is laid out as**, by what wrote it:

    - a report document's (``doc``, the report writer's): the page its stored document draws on its own snapshot
      (``basis="analysis"``, :attr:`~threetears.evals.analysis.report.CampaignReport.doc_page`), read as a stored
      document is, so it degrades rather than refuses
      (:func:`~threetears.evals.analysis.report.doc_page.store.read_report_doc`), its made line at its foot; the campaign's
      readings and folds are read off that snapshot's bundle, as the JSON form carries them. Where the campaign's
      evidence has moved since it was written (other runs, or a run it read unfinished has finished since), the page
      opens with code's one line saying what moved and to regenerate
      (:func:`~threetears.evals.analysis.evidence_moved.evidence_moved`, the check the campaign's listing reads too);
    - a retired writer's (``memo``, the memo writer's, or ``plan``, the report planner's): the code-only page with the
      retired writer's line on its first screen
      (:func:`~threetears.evals.analysis.report.campaign.answer_blocks.retired_generation`,
      :attr:`~threetears.evals.analysis.report.CampaignReport.unread_analysis_id`). Its stored memo or plan is never
      read.

    A report document this version no longer reads — its record does not validate, its snapshot is gone, holds no
    bundle or no longer reads, or the campaign no longer lays out over it — is laid out as a retired writer's is: the
    code-only page with the one regenerate line. Neither is ever refused. Either way the page is the campaign's
    (:class:`~threetears.evals.analysis.report.CampaignReport`).

    Costs no model call: every page is storage reads and arithmetic. It reads one analysis however many the campaign
    holds: the store picks the newest not archived (:meth:`AnalysisStore.load_reported_analysis`), so a read's memory
    does not grow with the analyses archived.

    :param host: The host: where the campaign and its analyses are read, and the vocabulary its evidence is
        assembled in when there is no analysis.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param trials: How much of each failed or lost trial the page lays out (:data:`TrialDetail`): by default their
        table alone, each row naming its stored result (``result_get`` reads it); ``all`` adds each one's full
        record, which is most of a large campaign's page. A report document's page lays the folds, each such record
        in them, after the document as its evidence record with ``all``, and none with ``table``.
    :param lead: The page's answer where its caller states its own (a harness whose eval reads a figure of its own),
        in place of the lead code writes on a code-only page
        (:func:`~threetears.evals.analysis.report.campaign.page.build_campaign_report`, ``lead``). A report document's
        page draws its own document, so it does not carry one. None for code's lead.
    :return: The page; its ``basis`` says which it is.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    reported = host.storage.load_reported_analysis(campaign_id, scope_id)
    if reported is None:
        return _code_only_page(host, campaign, trials=trials, lead=lead)
    if reported.report_doc_id is not None:
        try:
            read = read_report_doc(host.storage, reported.report_doc_id, scope_id)
        except NotFoundError as missing:
            return _stands_in(host, campaign, missing.message, trials=trials, unread_analysis_id=reported.id, lead=lead)
        except RefusedInput as unread:
            return _stands_in(host, campaign, unread.fault, trials=trials, unread_analysis_id=reported.id, lead=lead)
        return _doc_page(
            host,
            campaign,
            read,
            analysis_id=reported.id,
            trials=trials,
            lead=lead,
            observation_refs=reported.observation_refs,
        )
    # An analysis that links no report document was written by a retired writer (EvalAnalysis holds exactly one of a
    # memo, a plan and a document), so nothing of what it stored is read: code's page stands in for it.
    line = retired_generation(reported.basis) or NO_LONGER_READS
    return _stands_in(
        host,
        campaign,
        f"analysis {reported.id}",
        trials=trials,
        unread_analysis_id=reported.id,
        line=line,
        lead=lead,
    )


@luck_figured_once()
def report_doc_report(
    host: EvalHost, campaign_id: str, scope_id: str, report_doc_id: str, *, trials: TrialDetail = "table"
) -> CampaignReport:
    """One of the campaign's stored report documents, any version, laid out as :func:`campaign_report` lays out a
    report document's analysis: that document's page on its own snapshot, or, where this version no longer reads it,
    the code-only page with the one regenerate line, never refused.

    Read by its id, the page names no analysis (``analysis_id`` is None): what the campaign's report is stays
    :func:`campaign_report`'s answer. Its readings and folds are laid out over the campaign as the document's snapshot
    declared it, as every document's page is, so a version written before the campaign gained or lost an aspect or an
    arm reads as it was written.

    :param host: The host whose store holds the campaign and the document.
    :param campaign_id: The campaign the document was written for.
    :param scope_id: The scope they live in.
    :param report_doc_id: The document's id (``EvalAnalysis.report_doc_id``; a later version stores a new one).
    :param trials: How much of each failed or lost trial the page lays out (:func:`campaign_report`).
    :return: The page.
    :raises NotFoundError: No campaign with that id in the scope, or no report document with that id in the scope, or
        one written for another campaign, refused as soon as its record loads, before its snapshot is read. A record
        that does not validate cannot be attributed to a campaign: it reads as the code-only page of this one.
    """
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    try:
        read = read_report_doc(host.storage, report_doc_id, scope_id, campaign_id=campaign_id)
    except RefusedInput as unread:
        return _stands_in(host, campaign, unread.fault, trials=trials, unread_report_doc_id=report_doc_id)
    return _doc_page(host, campaign, read, analysis_id=None, trials=trials)


def _written_checks(bundle: CampaignBundle) -> CampaignBundle:
    """``bundle`` with each aspect naming its goal checks as a report document's page does: each through
    :func:`~threetears.evals.analysis.report.figure_keys.input_check_name` on the report input the bundle gives, the
    one call the document's own tables name a check by, over the one set of checks that input reads. So the evidence
    record laid out after the document names each check as the document's tables do and one page never carries a check
    under two forms. Only the presentation names move (``goal_check_names``, no part of any fingerprint); every reading
    stays as read."""
    read = report_input(bundle)
    aspects = []
    for aspect in bundle.aspects:
        names = {check: input_check_name(goal_check_measure(check), read) for check in aspect.named_checks()}
        aspects.append(
            aspect.model_copy(update={"goal_check_names": {check: name for check, name in names.items() if name}})
        )
    return bundle.model_copy(update={"aspects": aspects})


def _doc_page(
    host: EvalHost,
    campaign: EvalCampaign,
    read: StoredReportPage,
    *,
    analysis_id: str | None,
    trials: TrialDetail,
    lead: Sequence[ReportBlock] | None = None,
    observation_refs: Collection[str] | None = None,
) -> CampaignReport:
    """A stored report document's page, its readings and folds off its snapshot's bundle laid out over the campaign as
    that bundle declared it (what the document was written against, which its analysis's ``design_snapshot`` copies);
    the code-only page of ``campaign`` with the one regenerate line where the snapshot holds no bundle or its bundle
    no longer lays out (a bundle of any shape but this build's among them: it is refused, and regenerated). With
    ``trials="all"`` the folds follow the document, each failed or lost trial's record in them, as the code-only page
    draws them. A caller's ``lead`` shows only on the code-only page standing in: the document's page holds no blocks
    of its own.

    Served as the campaign's report (``observation_refs`` given: the runs its analysis read), the page opens with
    code's line saying so where the campaign's evidence has moved since
    (:func:`~threetears.evals.analysis.evidence_moved.evidence_moved`, the check its listing line reads too). A
    version read by its id is read as it was written, and says nothing of the campaign since. Either way it names the
    arms declared ahead that the evidence it was written over held no run of
    (:func:`~threetears.evals.analysis.planned_arms.awaited_arms_words`). Blocking."""
    try:
        return _doc_laid_out(
            campaign,
            read,
            analysis_id=analysis_id,
            trials=trials,
            moved=None if observation_refs is None else (host.storage, observation_refs),
        )
    except RefusedInput as unread:
        if analysis_id is None:
            return _stands_in(
                host, campaign, unread.fault, trials=trials, unread_report_doc_id=read.record.id, lead=lead
            )
        return _stands_in(host, campaign, unread.fault, trials=trials, unread_analysis_id=analysis_id, lead=lead)


def _doc_laid_out(
    campaign: EvalCampaign,
    read: StoredReportPage,
    *,
    analysis_id: str | None,
    trials: TrialDetail,
    moved: tuple[EvalStorage, Collection[str]] | None,
) -> CampaignReport:
    """A stored report document's page (:func:`_doc_page`'s), refused where its snapshot holds no bundle or its bundle
    no longer lays out over ``campaign``.

    :param moved: Where the campaign's runs are read and the runs the report's analysis read, for the page served as
        the campaign's report, which says where its evidence has moved since; None for a version read by its id.
    :raises RefusedInput: The snapshot holds no bundle, or its bundle no longer lays out; the remedy is to regenerate.
    """
    snapshot = read.snapshot
    if snapshot.bundle is None or snapshot.bundle_assembled_at is None:
        raise RefusedInput(
            f"report document {read.record.id}'s snapshot {snapshot.id} holds no bundle", remedy=NO_LONGER_READS
        )
    bundle = _written_checks(CampaignBundle.from_dict(snapshot.bundle, what=f"report snapshot {snapshot.id}"))
    declared = _with_declaration(campaign, bundle.declaration)
    # The document's page drops the campaign's own blocks, so each fold keeps what only those would state.
    page = _campaign_page(
        declared,
        bundle,
        assembled_at=snapshot.bundle_assembled_at,
        trials=trials,
        folds_alone=True,
        writer=IN_THE_WRITTEN_REPORT,
    )
    # Read against the campaign as it stands, never as the bundle declared it.
    said = evidence_moved(moved[0], moved[1], campaign, bundle).line if moved is not None else ""
    notices = {"moved": said, "awaited": awaited_arms_words(declared, bundle.readings.arm_labels()) or ""}
    return CampaignReport.model_validate(
        {
            **dict(page),
            "basis": "analysis",
            "analysis_id": analysis_id,
            "blocks": [],
            "doc_page": read.page.model_copy(update={key: line for key, line in notices.items() if line}),
            "report_doc": read.summary(),
            "doc_trials": trials == "all",
        }
    )


def _stands_in(
    host: EvalHost,
    campaign: EvalCampaign,
    why: str,
    *,
    trials: TrialDetail,
    unread_analysis_id: str | None = None,
    unread_report_doc_id: str | None = None,
    line: str = NO_LONGER_READS,
    lead: Sequence[ReportBlock] | None = None,
) -> CampaignReport:
    """The code-only page standing in for an analysis or a report document this version no longer reads: its first
    screen says so in the one line (``NO_LONGER_READS``, or the retired writer's), and its ``needs_regeneration`` is
    that line with why."""
    named = unread_analysis_id or unread_report_doc_id
    log.info("campaign %s's report %s reads code-only: %s", campaign.id, named, why)
    page = _code_only_page(
        host,
        campaign,
        trials=trials,
        unread_analysis_id=unread_analysis_id,
        unread_report_doc_id=unread_report_doc_id,
        unread_line=line,
        lead=lead,
    )
    return CampaignReport.model_validate({**dict(page), "needs_regeneration": f"{line} ({why})"})


def _code_only_page(
    host: EvalHost,
    campaign: EvalCampaign,
    *,
    trials: TrialDetail = "table",
    unread_analysis_id: str | None = None,
    unread_report_doc_id: str | None = None,
    unread_line: str = NO_LONGER_READS,
    lead: Sequence[ReportBlock] | None = None,
) -> CampaignReport:
    """The campaign's code-only page over its evidence assembled now, whatever analyses it holds.

    :param host: The host: where the campaign's runs, results and insights are read, and its vocabulary.
    :param campaign: The campaign.
    :param trials: How much of each failed or lost trial each fold lays out.
    :param unread_analysis_id: The campaign's analysis this version no longer reads, which the page stands in for,
        saying so in the one regenerate line; None for none.
    :param unread_report_doc_id: The report document, read by its id, that this version no longer reads and the page
        stands in for; None for none.
    :param unread_line: What ``unread_analysis_id`` was, as the line says it.
    :param lead: The page's answer where its caller states its own; None for code's lead.
    :return: The page, ``basis="code_only"``.
    """
    assembled_at = utc_now_iso()
    bundle = _assembled_campaign_bundle(campaign, storage=host.storage, profile=host.profile)
    return _campaign_page(
        campaign,
        bundle,
        assembled_at=assembled_at,
        trials=trials,
        unread_analysis_id=unread_analysis_id,
        unread_report_doc_id=unread_report_doc_id,
        unread_line=unread_line,
        lead=lead,
    )


def campaign_verdicts(host: EvalHost, campaign_id: str, scope_id: str) -> list[Verdict]:
    """Every verdict code reaches on the campaign's evidence as it stands now, typed — what a CI gate reads.

    The code-only page's :attr:`~threetears.evals.analysis.report.CampaignReport.verdicts` over the evidence assembled
    now — on every aspect, each guardrail, each bar on each cell, each contrast against the control, each naming its
    aspect — whether or not an analysis was generated: a gate rests on code's verdicts, never on an analyst's words,
    and an analysis's frozen surface holds no contrast. Costs no model call.

    :param host: The host whose store holds the campaign, and whose vocabulary its evidence is assembled in.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :return: The verdicts, aspect by aspect in the campaign's order, each in its page's order.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    return _code_only_page(host, _load_campaign(host.storage, campaign_id, scope_id)).verdicts


def campaign_stopped_short(host: EvalHost, campaign_id: str, scope_id: str) -> list[str]:
    """What stopped each run of the campaign that did not finish, as its code-only page opens with it over the
    evidence assembled now, or nothing where every run completed — what a CI gate asks before it reads a verdict.

    The one decision every surface asks (:func:`~threetears.evals.analysis.run_ending.stopped_short`), over each
    aspect's evidence: a gate that passed a campaign holding an unfinished run would pass contrasts computed with that
    run's partial results. Costs no model call.

    :param host: The host whose store holds the campaign, and whose vocabulary its evidence is assembled in.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :return: One line per aspect holding an unfinished run, in the campaign's order, named by its aspect where the
        campaign reads several; empty where every run completed.
    :raises NotFoundError: No campaign with that id in the scope.
    """
    page = _code_only_page(host, _load_campaign(host.storage, campaign_id, scope_id))
    labels = page.readings.arm_labels()
    several = len(page.aspects) > 1
    return [
        f"On {fold.heading}: {line.text}" if several else line.text
        for fold in page.aspects
        if (line := unfinished_line(fold.report.bundle, lambda key: labels.get(key, key))) is not None
    ]


# ---------------------------------------------------------------------------
# The person's call — recorded beside code's readings, never in place of them
# ---------------------------------------------------------------------------


def record_campaign_call(
    host: EvalHost,
    campaign_id: str,
    scope_id: str,
    *,
    arm: str,
    called_by: str,
    reason: str = "",
    floors_overridden: Sequence[str] = (),
    bars_overridden: Sequence[OverriddenBar] = (),
    analysis_id: str | None = None,
    made_by: Maker | None = None,
    model: str | None = None,
    on_behalf_of: str | None = None,
) -> EvalCampaign:
    """Record a call on a campaign: the arm decided, why, who made it, and every broken floor and missed bar it
    overrides.

    Code reports, the writer recommends, a person decides. The call is read against the readings of the page it will
    appear on — never against a memo's words: with ``analysis_id``, the readings frozen with that analysis, which must
    be the campaign's report (its newest analysis not archived); without, code's readings of the evidence as it stands
    now. It is refused where it would leave a warning unanswered: an arm with a broken floor is recorded only when ``floors_overridden`` names each such floor by its
    key, and an arm that misses an absolute bar only when ``bars_overridden`` names each such bar by its aspect and
    measure; naming one the arm did not break or miss is refused too, so an override always answers a warning the
    page shows. The arm is matched by its variant key, which is what is recorded: a derived arm's label can shift when
    a variant joins. A measurement (one arm) has nothing to decide between, so a call on one is refused. In a choice,
    an arm shown behind another on some aspect is never refused: the person decides, and the page sets a warning line
    beside the call for each such pair. A new call replaces the campaign's earlier one; the page dates whichever it
    holds, and says how many runs have joined since it was made. **Known limit:** only runs added since are counted;
    a run curated away, or a result scored late on a run the call already read, is not told apart.

    :param host: The host: where the campaign's runs, results and analyses are read, and its vocabulary.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param arm: The decided arm, by the label the page shows it under or by its variant key; the control's keeps it.
    :param called_by: Who made the call, as the recording surface knows them.
    :param reason: Why, in the decider's words.
    :param floors_overridden: The key (``Floor.key``) of each broken floor the call overrides.
    :param bars_overridden: Each missed bar the call overrides, by aspect and measure.
    :param analysis_id: The analysis whose memo the call was made over — the campaign's report; None for code's
        readings alone.
    :param made_by: Whether a person or a model made the call; None records neither, and the call reads as not
        recorded, never as a person's. Whoever calls this vouches for a person's: an action reaches it only through
        :func:`~threetears.evals.ops.campaign_record`, which asks the host first.
    :param model: The model that made a model's call, by id; set exactly when ``made_by`` is ``model``.
    :param on_behalf_of: Who a model made its call for; a model's call only.
    :return: The campaign as persisted, holding the call.
    :raises NotFoundError: No campaign with that id in the scope, or no analysis ``analysis_id`` in it.
    :raises ValidationFailedError: The campaign is a measurement; the arm is none of the campaign's; the analysis is
        another campaign's, archived, not the campaign's report, or frozen over a bundle of a shape this build no
        longer reads (generate it again); a broken floor or missed bar of the arm is not overridden, or an override names one the
        arm did not break or miss; or a floor or bar is named twice.
    :raises ConflictError: The campaign changed while its readings were read, or other writers kept changing it while
        this was recorded; nothing was written.
    """
    _refuse_a_misnamed_maker(made_by, model, on_behalf_of, what="call")
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    bundle = _decision_bundle(host, campaign, analysis_id)
    readings = bundle.readings
    if readings.kind == "measurement":
        raise ValidationFailedError(
            f"campaign {campaign_id} measures one arm, so there is nothing to decide between and no call to record",
            remedy="read its measures on its page (report_read); gather another arm's runs to make it a choice",
        )
    decided = _named_arm(bundle, campaign_id, arm)
    keys = {decided.variant_key, *resolve_control_arm(decided).variant_keys}
    broken = {status.floor for status in readings.broken_floors() if status.arm in keys}
    missed = {(status.aspect, status.measure) for status in readings.missed_bars() if status.arm in keys}
    named_bars = {(bar.aspect, bar.measure) for bar in bars_overridden}
    unanswered = [
        *(f"floor {key}" for key in sorted(broken - set(floors_overridden))),
        *(f"the bar on {measure} on {aspect}" for aspect, measure in sorted(missed - named_bars)),
    ]
    if unanswered:
        raise ValidationFailedError(
            f"{decided.label} breaks or misses {', '.join(unanswered)}, and the call does not override it",
            remedy=(
                "override each by name — floors_overridden takes a floor's key, bars_overridden a bar's aspect and "
                "measure — with the reason in `reason`, or decide another arm"
            ),
        )
    stray = [
        *(f"floor {key}" for key in sorted(set(floors_overridden) - broken)),
        *(f"the bar on {measure} on {aspect}" for aspect, measure in sorted(named_bars - missed)),
    ]
    if stray:
        raise ValidationFailedError(
            f"the call overrides {', '.join(stray)}, which {decided.label} does not break or miss",
            remedy="override only the broken floors and missed bars the page warns of for the decided arm",
        )
    try:
        call = CampaignCall(
            arm=decided.label,
            variant_key=decided.variant_key,
            reason=reason,
            floors_overridden=list(floors_overridden),
            bars_overridden=list(bars_overridden),
            analysis_id=analysis_id,
            run_ids=list(campaign.run_ids),
            called_by=called_by,
            made_by=made_by,
            model=model,
            on_behalf_of=on_behalf_of,
            evidence_fingerprint=bundle.fingerprint(),
        )
    except ValueError as invalid:
        raise ValidationFailedError(str(invalid), remedy="name each floor and each bar once") from invalid
    return _save_call(host.storage, campaign, call)


def _refuse_a_misnamed_maker(made_by: Maker | None, model: str | None, on_behalf_of: str | None, *, what: str) -> None:
    """Refuse a model named on what no model made, or a model's ``what`` naming no model.

    :raises ValidationFailedError: ``model`` is set exactly when ``made_by`` is not ``model``, or ``on_behalf_of`` is
        set on what no model made.
    """
    if (made_by == "model") != (model is not None) or (on_behalf_of is not None and made_by != "model"):
        raise ValidationFailedError(
            f"a model's {what} names its model, and only a model's {what} names a model or whom it was made for",
            remedy=f"record a model's {what} with its model (and on_behalf_of where it acted for someone), or a "
            "person's with neither",
        )


def _decision_bundle(host: EvalHost, campaign: EvalCampaign, analysis_id: str | None) -> CampaignBundle:
    """The readings a decision on ``campaign`` is read against: those frozen with ``analysis_id``, which must be the
    campaign's report, else code's readings of the evidence as it stands now.

    :raises NotFoundError: No analysis ``analysis_id`` in the scope.
    :raises ValidationFailedError: The analysis is not the campaign's report, or is frozen over a bundle of a shape
        this build no longer reads.
    """
    if analysis_id is None:
        return _assembled_campaign_bundle(campaign, storage=host.storage, profile=host.profile)
    try:
        return analysis_campaign_bundle(_reported_analysis(host.storage, campaign.id, campaign.scope_id, analysis_id))
    except RefusedInput as unread:
        # Frozen over a bundle of another shape: no decision can be read against it until it is generated again.
        raise ValidationFailedError.refusing(unread) from unread


def _named_arm(bundle: CampaignBundle, campaign_id: str, arm: str) -> CampaignArm:
    """The arm a caller names: by variant key, by the label its page prints, or by the label it is stored under.

    :raises ValidationFailedError: The arm is none of the campaign's; the remedy lists each arm's printed label beside
        its variant key.
    """
    printed = printed_arm_labels(bundle)
    decided = (
        next((each for each in bundle.arms if each.variant_key == arm), None)
        or next((each for each in bundle.arms if printed.get(each.variant_key) == arm), None)
        or next((each for each in bundle.arms if each.label == arm), None)
    )
    if decided is None:
        raise ValidationFailedError(
            f"campaign {campaign_id} has no arm {arm!r}",
            remedy="name one of its arms by the label its page shows or by its variant key: "
            + "; ".join(f"{printed.get(each.variant_key, each.label)!r} = {each.variant_key}" for each in bundle.arms),
        )
    return decided


def record_arm_disposition(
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
    model: str | None = None,
    on_behalf_of: str | None = None,
) -> ArmDisposition:
    """Record what was decided about one arm of a campaign: advanced, not advanced or stopped, why, and who decided.

    A screen ends with a decision about each arm, not one winner, and this records one: it never removes the arm,
    whose readings stay in every table, and it leaves every other arm's disposition as it was. A new disposition on
    an arm replaces that arm's earlier one. It is recorded with the campaign's runs and the bundle's fingerprint, read
    as :func:`record_campaign_call` reads them (with ``analysis_id``, the readings frozen with that analysis, which
    must be the campaign's report; without, code's readings of the evidence as it stands), so every page flags a
    disposition whose evidence moved after it. It works on a declared or an exploratory campaign alike. An arm adopted
    is the campaign's call (:func:`record_campaign_call`), never a disposition.

    :param host: The host: where the campaign's runs, results and analyses are read, and its vocabulary.
    :param campaign_id: The campaign.
    :param scope_id: The scope it lives in.
    :param arm: The arm, by the label its page prints for it, by the label it is stored under, or by its variant key.
    :param disposition: ``advanced``, ``not_advanced`` or ``stopped``.
    :param reason: Why, in the decider's words; required.
    :param decided_by: Who decided, as the recording surface knows them.
    :param analysis_id: The analysis whose report the decision was made over — the campaign's report; None for code's
        readings alone.
    :param made_by: Whether a person or a model decided; None records neither, and it reads as not recorded, never as
        a person's. Whoever calls this vouches for a person's: an action reaches it only through
        :func:`~threetears.evals.ops.campaign_disposition`, which asks the host first.
    :param model: The model that decided, by id; set exactly when ``made_by`` is ``model``.
    :param on_behalf_of: Who a model decided for; a model's decision only.
    :return: The disposition this call recorded, as stored on the campaign (its arm resolved to the stored label and
        variant key, its text as the model holds it). It is returned rather than found again on the campaign, where a
        later writer may already have replaced it.
    :raises NotFoundError: No campaign with that id in the scope, or no analysis ``analysis_id`` in it.
    :raises ValidationFailedError: The arm is none of the campaign's; the reason is blank; a model is named on what no
        model decided, or a model's decision names none; the analysis is another campaign's, archived, not the
        campaign's report, or frozen over a bundle of a shape this build no longer reads.
    :raises ConflictError: The campaign changed while its readings were read, or other writers kept changing it while
        this was recorded; nothing was written.
    """
    _refuse_a_misnamed_maker(made_by, model, on_behalf_of, what="disposition")
    campaign = _load_campaign(host.storage, campaign_id, scope_id)
    bundle = _decision_bundle(host, campaign, analysis_id)
    decided = _named_arm(bundle, campaign_id, arm)
    try:
        recorded = ArmDisposition(
            arm=decided.label,
            variant_key=decided.variant_key,
            disposition=disposition,
            reason=reason,
            analysis_id=analysis_id,
            run_ids=list(campaign.run_ids),
            evidence_fingerprint=bundle.fingerprint(),
            decided_by=decided_by,
            made_by=made_by,
            model=model,
            on_behalf_of=on_behalf_of,
        )
    except ValueError as invalid:
        raise ValidationFailedError(
            str(invalid), remedy="say why the arm was decided so, and on what figure"
        ) from invalid
    _save_disposition(host.storage, campaign, recorded)
    return recorded


def _reported_analysis(storage: AnalysisStore, campaign_id: str, scope_id: str, analysis_id: str) -> EvalAnalysis:
    """The analysis a call names, refused unless it is the campaign's report: its newest analysis not archived.

    :raises NotFoundError: No analysis with that id in the scope.
    :raises ValidationFailedError: It is another campaign's, archived, or not the newest of the campaign's live ones.
    """
    named = get_analysis(storage, analysis_id, scope_id)
    remedy = "name the analysis the campaign's page reports (report_read gives its analysis_id), or none"
    if named.campaign_id != campaign_id:
        raise ValidationFailedError(
            f"analysis {analysis_id} is not an analysis of campaign {campaign_id}", remedy=remedy
        )
    if named.archived:
        raise ValidationFailedError(f"analysis {analysis_id} is archived, so no page reports it", remedy=remedy)
    reported = storage.load_reported_analysis(campaign_id, scope_id)
    if reported is None or reported.id != analysis_id:
        raise ValidationFailedError(
            f"analysis {analysis_id} is not campaign {campaign_id}'s report: its page reports "
            f"{reported.id if reported is not None else 'no analysis'}",
            remedy=remedy,
        )
    return named


def _save_call(storage: EvalStorage, read: EvalCampaign, call: CampaignCall) -> EvalCampaign:
    """Write ``call`` onto the campaign ``read`` was, refusing when it has changed since: the call was read against
    its readings then.

    :return: The campaign as this wrote it.
    :raises ConflictError: The stored campaign's declaration or membership is no longer ``read``'s, or other writers
        kept changing it (:func:`~threetears.evals.kernel.campaign_writes.rewrite_campaign`).
    :raises NotFoundError: The campaign was deleted meanwhile.
    """

    def _called(current: EvalCampaign) -> EvalCampaign:
        _refuse_changed_since(current, read, what="call")
        return current.model_copy(update={"call": call})

    recorded = rewrite_campaign(storage, read.id, read.scope_id, _called).after
    log.info("eval.record_campaign_call campaign=%s scope=%s arm=%s", read.id, read.scope_id, call.variant_key)
    return recorded


def _refuse_changed_since(current: EvalCampaign, read: EvalCampaign, *, what: str) -> None:
    """Refuse the campaign as stored now (``current``) where its declaration or membership is no longer ``read``'s: a
    decision (``what``) read against ``read``'s readings would be recorded on another campaign.

    :raises ConflictError: The question, arms, aspects or floors changed since ``read``.
    """
    unchanged = ("question", "arms", "aspects", "floors")
    if any(getattr(current, field) != getattr(read, field) for field in unchanged):
        raise ConflictError(
            f"campaign {read.id} changed while its readings were read, so the {what} was read against another campaign",
            remedy=f"record the {what} again; it is read against the campaign as it stands",
        )


def _save_disposition(storage: EvalStorage, read: EvalCampaign, disposition: ArmDisposition) -> None:
    """Write ``disposition`` onto the campaign ``read`` was, replacing its arm's earlier one and keeping every other
    arm's, refusing when the campaign has changed since: the disposition was read against its readings then.

    :raises ConflictError: The stored campaign's declaration or membership is no longer ``read``'s, or other writers
        kept changing it (:func:`~threetears.evals.kernel.campaign_writes.rewrite_campaign`).
    :raises NotFoundError: The campaign was deleted meanwhile.
    """

    def _disposed(current: EvalCampaign) -> EvalCampaign:
        _refuse_changed_since(current, read, what="disposition")
        kept = [held for held in current.dispositions if held.variant_key != disposition.variant_key]
        return current.model_copy(update={"dispositions": [*kept, disposition]})

    rewrite_campaign(storage, read.id, read.scope_id, _disposed)
    log.info(
        "eval.record_arm_disposition campaign=%s scope=%s arm=%s disposition=%s",
        read.id,
        read.scope_id,
        disposition.variant_key,
        disposition.disposition,
    )


# ---------------------------------------------------------------------------
# The insight ledger
# ---------------------------------------------------------------------------


def list_insights(
    storage: AnalysisStore,
    scope_id: str,
    *,
    subject_id: str | None = None,
    scope: str | None = None,
    source_campaign_id: str | None = None,
) -> list[EvalInsight]:
    """List insights in a storage scope, newest observation first.

    ``scope_id`` is the storage partition; ``scope`` below is the insight's own free-prose
    field describing what it holds for, and the two are unrelated.

    The ledger read that makes an insight's id reachable at all: generation
    reports how many it minted, and the bundle feeds prior insights back to
    the generator, but neither hands an operator the id of one that turned out
    to be wrong.

    **``scope`` matches by substring, case-insensitively, and the two id
    filters do not.** That asymmetry is the point rather than an oversight.
    ``scope`` is declared free prose on the model itself and a real store holds
    long sentences in it, so an exact match is not a filter anyone can
    type: **every** hand-formed ``scope`` argument returned an empty list, and
    an empty list is indistinguishable from a truthful "no insights here" —
    the silent-empty-filter defect on a second surface. ``subject_id`` and
    ``source_campaign_id`` are ids, taken from a listing rather than composed,
    and a substring match over an id would silently widen a filter that reads
    as exact.

    **An unmatched ``scope`` is refused, an unmatched id is not.** A refusal
    says "this cannot be what you meant", and for free prose with no
    discoverable vocabulary that is true — the caller has no way to learn what
    exists except by being told. For an id it is not: an id that matches
    nothing is a real answer ("that campaign minted no insights"), and the
    caller can re-check the id where they got it. The MCP surface names what it
    searched on an empty id-filtered read instead; REST returns the empty list
    its ``response_model`` promises.

    The substring filter runs here rather than in storage because
    ``query_insights`` builds ``field_eq`` for ``by_doc_type``, which has no
    substring channel — and because ``query_insights`` passes no limit, so an
    unfiltered read already materialises the scope's whole ledger and
    filtering it in memory is strictly less work than the call every bare
    listing makes. (``by_doc_type`` itself does take ``limit``;
    what has no limit is this caller.)

    **That is an invariant now, not an observation.** A substring filter
    applied after the read is only correct while the read returns the whole
    set: page ``query_insights`` and this silently becomes "matches within the
    first page", which reports a filtered miss as an absence. The constraint is
    recorded on ``query_insights`` too, and a growing ledger will
    eventually force the question — an unbounded ledger cannot be read whole
    forever, and whoever bounds it owes this filter a substring channel.

    :param storage: Where the insight ledger is read.
    :param scope_id: The storage scope whose ledger to read.
    :param subject_id: Optional equality filter on the subject an insight is about.
    :param scope: Optional case-insensitive SUBSTRING filter over the insight's
        free-text scope.
    :param source_campaign_id: Optional equality filter on the minting campaign.
    :return: The matching insights, newest observation first.
    :raises ValidationFailedError: ``scope`` was given and matched no insight.
    """
    insights = storage.query_insights(
        scope_id,
        subject_id=subject_id,
        source_campaign_id=source_campaign_id,
    )
    if scope is None:
        return insights

    needle = scope.strip().casefold()
    # prose-canary: allow — an operator's own search term filtering insights, not code judging what a model wrote
    matched = [insight for insight in insights if needle in insight.scope.casefold()]
    if matched:
        return matched

    present = sorted({insight.scope for insight in insights if insight.scope})
    shown = ", ".join(f"'{value[:60]}'" for value in present[:_SCOPE_SAMPLE])
    more = f" (+{len(present) - _SCOPE_SAMPLE} more)" if len(present) > _SCOPE_SAMPLE else ""
    vocabulary = f" Scopes present: {shown}{more}." if present else " No insight in this set records a scope at all."
    named = describe_insight_id_filters(subject_id, source_campaign_id)
    narrowed = f" (already narrowed by {named})" if named else ""
    raise ValidationFailedError(
        f"No insight's scope contains {scope!r}. Searched {len(insights)} insight(s){narrowed}.{vocabulary}",
        remedy="name a scope one of them records; `scope` matches by substring, case-insensitively",
    )


if TYPE_CHECKING:

    def _eval_storage_satisfies_the_port(storage: EvalStorage) -> None:
        """Hold the engine's own store to this consumer's port, so a drifted signature fails typecheck."""
        stores: tuple[AnalysisStore, CampaignReadStore] = (storage, storage)
        del stores


__all__ = [
    "AnalysisGenerationEstimate",
    "AnalysisStore",
    "DEFAULT_WRITER_UNRESOLVED",
    "report_doc_report",
    "describe_insight_id_filters",
    "get_analysis",
    "assemble_campaign_bundle",
    "require_evidence",
    "inspect_analysis_bundle",
    "campaign_report",
    "campaign_stopped_short",
    "campaign_verdicts",
    "record_campaign_call",
    "record_arm_disposition",
    "inspect_campaign_bundle",
    "running_analysis_attempt",
    "list_insights",
    "record_written_generation",
    "WrittenAttempt",
]
