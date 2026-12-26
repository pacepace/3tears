"""Closed context-bundle assembler for the eval analysis subsystem.

An analysis is a *closed system*: the report writer reads a **pre-assembled context bundle** — the computed
reporting lenses' data plus a coverage map and prior insights — frozen into the report input its tools read, and the
:class:`~threetears.evals.kernel.campaign.EvalAnalysis` is stored over it. Nothing fetches while the writer works; the
bundle *is* the context. This module builds that bundle.

Why closed matters: to A/B a writer you write again over a **fixed** bundle and compare. So the bundle is fingerprinted
(:meth:`AnalysisContextBundle.fingerprint`, ``v2:`` and a sha256 over its canonical JSON with every float
rounded to twelve significant figures) and
that fingerprint is stamped onto every analysis' ``generation`` provenance — two
prompts run over the same fingerprint are comparable apples-to-apples.

**Reads reporting, never the runner.** The assembler composes existing reporting
lenses (:mod:`threetears.evals.analysis.lenses`: ``compute_comparison_sets`` / ``compute_frontier`` /
``compute_program_budget``, over :mod:`threetears.evals.analysis.reporting`'s ``project_score_records``),
the core ``stats`` / ``identity`` helpers, and storage. It introduces **no new scoring statistics** —
quality/cost/frontier math stays in the lenses; the only aggregation here is
descriptive telemetry (per-measure distributions and category counts, token sums)
that the lenses do not provide and the golden analysis ranks
on, plus a structural per-lever coverage map. The derivations it composes live in the sibling modules of
:mod:`threetears.evals.analysis.bundle`; this module holds the store port and the composition itself. The allowed-dependency matrix
(``tests/test_package_matrix.py``) holds the ``threetears.evals.analysis`` package to
``schema``, ``kernel`` and itself — the run package's runner, simulator and judge included — and every module
of the engine is placed in a package, so no edge escapes it.

**Determinism.** Given the same runs + results + insights, the bundle — and thus
its fingerprint — is byte-identical: inputs are sorted before every lens call, every
time value derives from the runs and results rather than from the wall clock, and the
canonical encoding sorts keys. Those time values are ``window`` (from run
``created_at``), ``measurement_windows`` and ``first_result_at``, which derive from result ``scored_at`` — a
DIFFERENT field, and the reason a fixture fix once took four passes: this line said "only ``window``/``created_at``",
so pinning ``created_at`` alone looked complete while the measurement windows' ``start`` and ``end`` still moved. The generation timestamp and token cost are
*not* in the bundle — they live on ``GenerationProvenance``, set at generate time.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from dataclasses import replace
from typing import TYPE_CHECKING, NamedTuple, Protocol

from threetears.evals.analysis.aa_check import AaPair, aa_checks, aa_pairs
from threetears.evals.analysis.aspects import aspect_view
from threetears.evals.analysis.agreement import (
    judge_agreement,
    judge_self_agreement,
    inter_judge_agreement,
    person_scores_by_result,
    unit_judge_agreement,
)
from threetears.evals.analysis.judge_drift import judge_drift
from threetears.evals.analysis.shown import called_at_most
from threetears.evals.analysis.significance import read_share
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.style import LATE_COMPARISON
from threetears.evals.analysis.judge_noise import with_rescore_noise
from threetears.evals.analysis.revisions import refuse_pooled_revisions
from threetears.evals.analysis.judge_profiles import judged_ratings, judged_unit_ratings, judges_tiers
from threetears.evals.analysis.arms import ELISION, arm_names
from threetears.evals.analysis.contention import (
    withheld_latency,
    withhold_contended_latency,
)
from threetears.evals.analysis.cells import (
    pool_observations,
    MEASURE_DEFINITIONS_DIMENSION,
    rig_of,
    split_on_served_model,
    subject_key_instabilities,
)
from threetears.evals.kernel.numbers import format_number
from threetears.evals.analysis.reporting import (
    attested_served_models,
    model_identity_disclosure,
    served_attestation_disclosure,
    project_score_records,
    request_settings_disclosure,
    request_settings_readings,
    served_level,
    unconfirmed_model_identities,
)
from threetears.evals.analysis.measurement_windows import measurement_window
from threetears.evals.analysis.lenses.comparison_sets import compute_comparison_sets
from threetears.evals.analysis.lenses.frontier import compute_frontier, hold_no_late
from threetears.evals.analysis.lenses.program_budget import compute_program_budget
from threetears.evals.analysis.completeness import completeness_disclosure
from threetears.evals.analysis import reads as read_tier
from threetears.evals.analysis.reads import hold_to_read_budget
from threetears.evals.kernel.analysis_measures import MeasureCollection, MeasureSummary, observed_name
from threetears.evals.kernel.campaign import EvalInsight, derive_window
from threetears.evals.kernel.build_stamp import package_version
from threetears.evals.kernel.judge_cases import JUDGE_KIND
from threetears.evals.kernel.run_pages import VERBATIM_RESULT_FIELDS
from threetears.evals.kernel.declaration import aware_instant, lever_names_of, resolve_control_arm
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.scoring import PassStandard, case_pass_checks, case_readings, measure_catalog_of
from threetears.evals.kernel.metrics import (
    MetricDescriptor,
    describe_measure,
    declaration_of,
)
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import (
    CalibrationRating,
    UnitRating,
    EvalResult,
    MeasureDeclaration,
    replicate_of,
)
from threetears.evals.analysis.bundle.caps import (
    capped,
    MAX_NEXT_EXPERIMENTS,
    MAX_REFUSED_MERGES,
)
from threetears.evals.analysis.bundle.schema import (
    LEVEL_TEXT_CHARS,
    LeverFacts,
    RunSummary,
    VersionsCounted,
    AnalysisContextBundle,
    ComparisonFamily,
    FamilyComparison,
    ClaimCheckReading,
    ClaimQuestionCheck,
    host_declarations_digest,
)
from threetears.evals.analysis.bundle.evidence import ResultsDigest, evidence_manifest
from threetears.evals.analysis.bundle.insights import (
    carried_insights,
    retracted_insights,
)
from threetears.evals.analysis.bundle.observations import (
    classify_apparatus,
    measure_definition_levels,
    observations_of,
    variant_key_of_run,
)
from threetears.evals.analysis.bundle.measures import (
    failures_as_misses,
    goal_check_proofs_of,
    negative_values_of,
    measures_walked_once,
)
from threetears.evals.analysis.bundle.design import (
    read_apparatus_levels,
    read_unconfounded_levels,
    group_runs_by_arm,
    campaign_design,
    declared_level_names,
    read_lever_levels,
    name_arms,
    SurfaceFolds,
)
from threetears.evals.analysis.bundle.confounds import apparatus_confounds, confound_catalog
from threetears.evals.analysis.bundle.mechanisms import (
    arm_mechanisms,
    arm_production_footings,
    arm_served_models,
    design_with_mechanism_confounds,
    mechanism_observations,
    served_models,
)
from threetears.evals.analysis.bundle.config import declared_axis_ids
from threetears.evals.analysis.bundle.divergence import scope_divergences
from threetears.evals.analysis.bundle.telemetry import model_versions, digest_run, telemetry_rollup
from threetears.evals.analysis.bundle.coverage import (
    coverage_map,
    declared_crossing,
    factor_aliasing,
    unexercised_factors,
)
from threetears.evals.analysis.bundle.cell_reads import (
    cell_measures,
    cell_strata,
    judged_measures,
    group_results_by_cell,
    cell_arm_exclusions,
    projected_readings,
    unanswered_cases,
    differential_exclusions,
)
from threetears.evals.analysis.bundle.bars import bar_adjudications, read_frontier_bar, verdict_order
from threetears.evals.analysis.bundle.cell_notes import (
    all_failed,
    cost_unmeasured,
    held_fixed_reading,
    contended_latency_cells,
    short_cells,
)
from threetears.evals.analysis.bundle.comparisons import (
    multiple_comparisons,
    aspect_looks,
    AspectLooks,
    Undecided,
    called_nothing,
    called_together,
    aspect_tests,
    reading_scope,
)
from threetears.evals.analysis.bundle.judges import judge_change
from threetears.evals.analysis.bundle.counted import (
    AspectVersions,
    CountedReadings,
    VersionRun,
    Counting,
    count_versions,
    ordered,
    ran_apart,
    trials_unrun,
    version_runs,
)
from threetears.evals.analysis.bundle.deciding import decides_a_choice, what_decides
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.floors import aspect_pass_rate, margin_held
from threetears.evals.schema.hashing import input_digest
from threetears.evals.analysis.bundle.trials import (
    bet_places,
    declared_pass_checks,
    holds_a_check,
    redrawn_cells,
    taken_up,
    trials_and_census,
)
from threetears.evals.analysis.bundle.time_axis import time_axis
from threetears.evals.analysis.bundle.surface import measure_catalog
from threetears.evals.kernel.host.measures import MeasureRegistry

if TYPE_CHECKING:  # runtime models — TYPE_CHECKING-only to keep the runtime import graph minimal.
    from threetears.evals.kernel.campaign import EvalCampaign
    from threetears.evals.kernel.declaration import AspectDesign
    from threetears.evals.kernel.judge_profiles import EvalJudgeProfile
    from threetears.evals.schema.claim_read import ClaimRead
    from threetears.evals.kernel.result_reading import ResultView
    from threetears.evals.schema.models import EvalCaseStratum, EvalRun, EvalTemplate, JudgeEvidence


log = get_logger(__name__)


class CampaignReadStore(Protocol):
    """The reads assembling a campaign's context bundle needs, each a batch: ten, and an eleventh, the claim reads,
    where a member run's template declares a claim criterion.

    **Every read but the results is one store call however large the campaign.** A host's store may open a connection
    per call, so a read per template, per insight or per trial grows with the campaign until it outruns the host's
    call budget: assembly asks each of these once, or twice for the ratings (the runs', then, only when a judged score
    carries a label key, the scope's). The results are read as their readings
    (:meth:`iter_result_readings`), which hold a result in a fraction of its bytes. On
    :class:`~threetears.evals.kernel.storage.EvalStorage` that is one store call over a store that narrows its own rows
    (:class:`~threetears.evals.schema.store_port.ResultReadings`), and otherwise one key read per run plus one read by
    id per :data:`~threetears.evals.kernel.storage.READINGS_PAGE` results. The kept trials are then read whole, by id,
    in one more call.

    Cut to what :func:`assemble_context_bundle` calls rather than to what a
    storage layer offers: the bundle reads member runs (in one batch, without the
    payload paths the host declares a listing may leave out), each run's results as readings, the kept trials' results whole (for the judge's
    reasons), the stratum each of their cases declares, the
    people's calibration ratings of those results, the templates the runs were judged
    against and the scope's stored judge profiles (for the tier of a judge whose own
    evidence decides none), the judge evidence of the trials the bundle keeps, in one read (what each case asked and
    what its judge was handed), the subject's prior insights, and — for an insight that names one — whether the
    analysis that minted it is archived, and writes nothing at all. That flag is read
    because archiving an analysis RETRACTS what it minted (:func:`retracted_insights`),
    and it is a fact about the analysis, not the insight. Only the flag is asked for, so
    one stored analysis a newer validator rejects cannot abort assembly. A wider port would hand a
    second consumer a contract naming templates and campaigns to implement for a
    function that asks neither.

    Structural, so a host's own storage satisfies it by having the methods —
    :class:`~threetears.evals.kernel.storage.EvalStorage` does, with no
    inheritance and no registration.

    Every read is within the campaign's scope, which holds its runs, their results, and
    the insights and analyses minted over it. Positional parameters are positional-only,
    so an implementation's own parameter names never have to match the port's.
    ``scope_id`` is the engine's word for a partition it never interprets.
    """

    def load_eval_runs(
        self, run_ids: Sequence[str], scope_id: str, /, *, elide_payload: frozenset[str]
    ) -> list[EvalRun]:
        """Load the named runs within a scope in one read, leaving ``elide_payload`` out of each payload.

        A run that does not resolve there is absent from the answer.

        **Every returned run must record what the read left out**: an implementation calls
        :meth:`~threetears.evals.schema.models.EvalRun.note_elided_payload` with ``elide_payload`` on each run
        it returns. The store's projection cannot say so itself — a document with a path left out
        looks exactly like one stored without it — and an unmarked run reads as whole, so rebuilding
        the host's subject from it, or writing it back, proceeds with the value silently gone
        instead of refusing.
        """
        ...

    def iter_result_readings(self, run_ids: Sequence[str], scope_id: str, /) -> Iterable[ResultView]:
        """Every result belonging to any of the named runs within a scope, each as the readers read it
        (:class:`~threetears.evals.kernel.result_reading.ResultView`): its compact reading, or the result itself.

        Walked once. A run named twice is read once. The order is free: assembly orders the results itself.
        :meth:`~threetears.evals.kernel.storage.EvalStorage.iter_result_readings` is the reference implementation.
        """
        ...

    def load_eval_results(
        self, result_ids: Sequence[str], scope_id: str, /, *, elide: Sequence[str] = ()
    ) -> list[EvalResult]:
        """The named results within a scope, in one read by id, each without the fields ``elide`` names (the store
        never ships them, and each reads as none); an id naming no result there is skipped.

        Read for the trials the bundle keeps (at most :data:`~threetears.evals.analysis.bundle.caps.MAX_TRIALS`), whose
        rows show the judge's reasons, which a reading leaves out.
        """
        ...

    def load_case_strata(self, test_case_ids: Sequence[str], scope_id: str, /) -> list[EvalCaseStratum]:
        """The stratum each named test case declares, within a scope, in one read; an absent case is skipped.

        Read so each cell can be summarised again per kind of case (:attr:`CellFacts.strata`). Only the
        stratum is asked for, so a case's stimulus — the host's, and possibly large — is never shipped.
        """
        ...

    def query_calibration_ratings(
        self, scope_id: str, /, *, run_ids: Sequence[str] | None = None
    ) -> list[CalibrationRating]:
        """Every calibration rating within a scope, or of the results of any of several runs, oldest first, in one read
        — unpaged."""
        ...

    def query_unit_ratings(self, scope_id: str, /) -> list[UnitRating]:
        """Every unit rating within a scope, oldest first, in one read: what people said of the units a unit
        dimension's judge scored, asked only where one scored any."""
        ...

    def query_insights(self, scope_id: str, /, *, subject_id: str) -> list[EvalInsight]:
        """Every insight recorded against a subject in a scope, newest observation first."""
        ...

    def analyses_archived(self, analysis_ids: Sequence[str], scope_id: str, /) -> dict[str, bool]:
        """Whether each named stored analysis is archived, by id, in one read; one that no longer resolves is absent."""
        ...

    def load_templates(self, template_ids: Sequence[str], scope_id: str, /) -> list[EvalTemplate]:
        """The named templates within a scope, archived or not, in one read; one that does not resolve is absent.

        Read for the name and revision of each (two revisions of one template never pool), and the wording of each
        criterion the campaign's judges were asked, which a stored judge profile is keyed by (#628) and each trial
        shows. A template edited after a run read another wording, and the run's judges' criterion then reads as
        unknown.
        """
        ...

    def query_judge_profiles(self, scope_id: str, /) -> list[EvalJudgeProfile]:
        """Every stored judge profile in a scope — unpaged, since a judge's profile is looked up among them (#628)."""
        ...

    def query_claim_reads(self, scope_id: str, /, *, campaign_id: str | None = None) -> list[ClaimRead]:
        """The claim reads in a scope drawn over one campaign, oldest first: what a claim criterion's judge was checked
        against people by (``ClaimRead.report``), one read per campaign, asked only where a member run's template
        declares a claim criterion."""
        ...

    def load_judge_evidence(self, result_ids: Sequence[str], scope_id: str, /) -> dict[str, JudgeEvidence]:
        """What each named result's judge was handed, by result id, in one read; a result with none is absent.

        Read for what each kept trial shows a reader — what its case asked and the tail of what the judge was handed —
        once, for every result that records a trace (``EvalResult.has_trace``) among the trials the bundle keeps. Only
        the evidence is asked for, so a trace's turns and spans are never shipped.
        """
        ...


def _launch_disclosure(runs: Collection[EvalRun]) -> str | None:
    """Say that one launch's arms ran side by side each at its own width, co-loading their providers.

    When the runs ran is never said: arms measured minutes, hours or days apart are one experiment while nothing that
    decides their result changed (owner, 2026-10-23), so neither runs started apart nor arms run one after another
    carry a sentence. What co-loading changes is not time but capacity: a provider rationing one arm's calls more than
    another's shrinks that arm's sample.

    :param runs: The resolved member runs.
    :return: The sentence, or None where no launch of two or more of them ran its arms concurrently.
    """
    # Decided on the members alone: an arm adopted from a concurrent launch whose sibling arms sit in another campaign
    # is not flagged, since the read store reads a campaign's own runs and not its launches. What co-loading costs such
    # an arm still shows where it lands: its exclusions (`differential_exclusions`) and its latency, withheld where read
    # under concurrency (`latency_contended`).
    grouped: dict[str, list[EvalRun]] = {}
    for run in runs:
        if run.launch_group_id is not None:
            grouped.setdefault(run.launch_group_id, []).append(run)
    concurrent = [
        group for group in grouped.values() if len(group) > 1 and any(r.arm_schedule == "concurrent" for r in group)
    ]
    if not concurrent:
        return None
    count = sum(len(group) for group in concurrent)
    return (
        f"These {count} runs were launched together with their arms side by side, each at its own width, so "
        "they loaded their providers at once: a provider rationing one arm's calls more than another's shrinks "
        "that arm's sample, and a difference between them in failures, exclusions or latency can come from the "
        "host's capacity as well as from their settings."
    )


def _first_result_at(scored_at: Sequence[str]) -> tuple[str | None, int]:
    """The earliest of ``scored_at`` that can be ordered, as stored, and how many cannot be: one stamp with no offset
    never hides when the others became visible. None with no orderable stamp."""
    ordered: list[tuple[datetime, str]] = []
    untimed = 0
    for stamp in scored_at:
        try:
            ordered.append((aware_instant(stamp, "a result"), stamp))
        except ValueError:
            # NOSILENT: counted, and the page says whether a criterion came after such a result is not known
            untimed += 1
    return (min(ordered)[1] if ordered else None), untimed


#: The operation a bundle past the read budget is refused as, in its refusal and its log line.
_BUNDLE_LENS = "assemble_context_bundle"

#: How a bundle past the read budget narrows: the refusal's remedy begins with it.
_NARROW_THE_BUNDLE = (
    "assemble a campaign of fewer member runs, or archive the members it need not read, or, where the call takes one, "
    "name one aspect that reads fewer runs (aspect)"
)


# Every fold below pools the same results, so each result's measure walk is read once per assembly.
@measures_walked_once()
def assemble_context_bundle(
    campaign: EvalCampaign,
    *,
    aspect: str | None = None,
    storage: CampaignReadStore,
    insights_as_of: str | None = None,
    profile: HostProfile,
) -> AnalysisContextBundle:
    """Assemble the closed context bundle for a campaign's runs.

    **What it calls, and its A/A checks, are the campaign's.** The rows a campaign is decided on are called together over
    every aspect (:func:`~threetears.evals.analysis.bundle.comparisons.called_together`), and an arm set up again is read as
    one family over them too (:func:`~threetears.evals.analysis.aa_check.aa_checks`). So a bundle holds both where the
    campaign has this aspect alone; a campaign of several fills every aspect's in :func:`assemble_aspects`, and an aspect
    of it assembled here alone calls nothing, each row saying why, and holds no check.

    Loads the campaign's member runs + their results from the campaign's own
    ``scope_id`` — the only scope its members can live in — composes the ``reporting`` lenses
    over them, derives the coverage map and telemetry rollup, pulls the subject's
    prior insights — less any an archived analysis minted, which are named in
    ``retracted_insights`` instead — and returns a deterministic, fingerprintable bundle. Runs that
    don't resolve in the scope are reported in ``unresolved_run_ids``, and runs an
    operator archived in ``archived_run_ids``, rather than either being silently
    dropped. **Nothing fetches** beyond these reads.

    Archived runs are held out of every lens because this bundle is what a paid
    generation reads: a run archived precisely because its observation is junk —
    cancelled mid-flight, or produced by an apparatus since found broken — would
    otherwise enter each aggregate with nothing marking it, which is the failure the
    archive surface exists to end.

    **One aspect at a time.** A bundle reads one aspect of the campaign
    (:func:`~threetears.evals.analysis.aspects.aspect_view`): its runs, its template, and what the campaign declared as that aspect reads it. Nothing here reads the stored
    campaign's own fields, so how a campaign holds its aspects is the view's business alone.

    :param campaign: The campaign whose runs to summarise.
    :param aspect: The label of the aspect to read; None reads the campaign's only aspect.
    :param storage: Eval storage — the read surface for runs, results, and insights.
    :param insights_as_of: Read the subject's prior insights as the ledger stood at this
        instant — only those observed strictly before it. ``None`` reads the whole
        ledger, which is what a generation launched now reads. A re-assembly FOR a stored
        analysis passes the instant that analysis's bundle was assembled: the generation
        fingerprints its bundle before it saves the insights it mints, and another analysis can
        mint during the provider call, so without the cutoff an analysis would re-assemble with
        insights it never read and could not reproduce itself. Compared as the ISO-8601 strings both stamps are written
        as. Retraction composes with it rather than being dated by it: of the insights read as of
        this instant, those whose analysis is archived NOW are retracted, because an archive
        says the insight was false when it was read too.
    :param profile: The host whose vocabulary this reads.
    :return: A schema-valid, JSON-serializable :class:`AnalysisContextBundle`.
    :raises RefusedInput: ``aspect`` is None and the campaign has several aspects, or it names none of them.
    :raises ValidationFailedError: The runs it reads are estimated past
        :data:`~threetears.evals.analysis.reads.BUNDLE_READ_BUDGET` results by their matrices (refused before any
        result is read), or their read returned more than it.
    """
    read = _assembled(campaign, aspect=aspect, storage=storage, insights_as_of=insights_as_of, profile=profile)
    bundle = read.bundle
    if len(campaign.aspects) <= 1:
        _call_together(campaign, [read])
    elif read.undecided is not None:
        _put_versions(bundle, VersionsCounted(unfinished=sorted(read.undecided.unfinished)))
        if bundle.multiple_comparisons.families:
            (family,) = bundle.multiple_comparisons.families
            _put_families(bundle, [called_nothing(family)])
    return bundle


class _Assembled(NamedTuple):
    """One aspect as its runs alone give it, before its campaign's aspects are read together.

    :ivar bundle: Its bundle, with no A/A check and nothing called.
    :ivar pairs: Its arms set up again, tested and not yet corrected.
    :ivar undecided: The comparisons it is decided on, tested and not yet called; None on a quick comparison, whose are.
    :ivar runs: The runs it holds or held, as the campaign counts its versions.
    :ivar looks: How often each of its contrasts was looked at.
    """

    bundle: AnalysisContextBundle
    pairs: list[AaPair]
    undecided: Undecided | None
    runs: list[VersionRun]
    looks: AspectLooks


def _over_versions(undecided: Undecided, label: str, counting: Counting, most: int) -> Undecided:
    """What decides one aspect, over the versions the campaign counts there; an aspect nothing has tested yet is counted at
    the most any other is decided on (``most``), since its own first results may bring as many."""
    counted = undecided._replace(versions=counting.on(label), late=counting.late[label])
    if counted.open_ended and not counted.tested:
        return counted._replace(each=max(counted.each, most))
    return counted


def _call_together(campaign: EvalCampaign, aspects: Sequence[_Assembled]) -> None:
    """Settle which versions the campaign counts on each aspect, call every row it is decided on together, over all its
    aspects, and write each aspect's back
    (:func:`~threetears.evals.analysis.bundle.comparisons.called_together`), with its A/A checks, read at the looks its
    calls are. A quick comparison's rows are decided already.

    An aspect with no comparison to count its readings by counts the larger of what its declaration foresees and the most
    any aspect with one is decided on: an axis its question names may bring more than one, and too many counted early only
    withholds a call, where too few would lose one later.

    :param campaign: The campaign.
    :param aspects: Every aspect of it, in its order.
    """
    declared = {aspect.label: aspect for aspect in campaign.aspects}
    counting = count_versions(
        campaign,
        [
            AspectVersions(
                one.bundle.aspect,
                asked=min(
                    (
                        at
                        for stamp in (declared[one.bundle.aspect].asked_at, declared[one.bundle.aspect].declared_at)
                        if (at := ordered(stamp)) is not None
                    ),
                    default=None,
                ),
                planned=one.looks.in_force_since(),
                runs=one.runs,
            )
            for one in aspects
        ],
    )
    open_: list[tuple[AnalysisContextBundle, Undecided, set[str], Sequence[VersionRun]]] = []
    most = max(
        (one.undecided.each for one in aspects if one.undecided and one.undecided.tested and one.undecided.open_ended),
        default=0,
    )
    choice = campaign.control is None and all(arm.role != "control" for arm in campaign.planned_arms)
    decided: dict[str, CountedReadings] = {}
    for one in aspects:
        if one.undecided is None:
            continue
        bundle, label = one.bundle, one.bundle.aspect
        late = counting.late[label]
        undecided = _over_versions(one.undecided, label, counting, most)
        decided[label] = (
            CountedReadings(_pairs, int(decides_a_choice(bundle)), 1)
            if choice
            else CountedReadings(
                int,
                undecided.each,
                one.undecided.foreseen,
                open_ended=undecided.open_ended,
                tested=bool(undecided.tested),
            )
        )
        if late and any(late.isdisjoint(pair.arms) for pair in one.looks.pairs):
            # A late version's looks are its own: they spend nothing of what the others may.
            looks = one.looks.over(late)
            undecided = undecided._replace(taken=1 if looks is None else looks.taken)
            _put_looks(bundle, looks)
        if late:
            _claim_nothing_of(bundle, late)
        held = {run.version for run in one.runs if run.read and run.first is not None}
        open_.append((bundle, undecided, held, one.runs))
    over_additions = counting.over_additions(decided)
    reads = [(one.planned, one.taken) for _, one, *_ in open_]
    at_most = None if over_additions is None else called_at_most(over_additions, reads)
    for bundle, undecided, held, runs in open_:
        side = None if choice else bundle.design.control_arm
        control = None if side is None else side.variant_key
        _put_versions(
            bundle,
            VersionsCounted(
                counted=len(undecided.versions),
                late=sorted(version for version in undecided.late if version in held),
                unfinished=sorted(undecided.unfinished),
                called_at_most=at_most if at_most is not None and at_most > SIGNIFICANCE_ALPHA else None,
                untimed=at_most is None,
                ran_apart=ran_apart(runs, control, undecided.versions),
            ),
            shown=len(held & set(undecided.versions)),
        )
    families = called_together(
        [(next(iter(bundle.multiple_comparisons.families), None), undecided) for bundle, undecided, *_ in open_],
        at_most=at_most,
    )
    for (bundle, *_), family in zip(open_, families, strict=True):
        if family is not None:
            _put_families(bundle, [family])
    read_at = {bundle.aspect: (undecided.planned, undecided.taken) for bundle, undecided, *_ in open_}
    checked = aa_checks(
        [one.pairs for one in aspects], [read_at.get(one.bundle.aspect, _looks_of(one)) for one in aspects]
    )
    for one, checks in zip(aspects, checked, strict=True):
        if one.pairs:
            one.bundle.checks = checks
        _mark_inside_the_margin(one.bundle)


def _looks_of(one: _Assembled) -> tuple[int | None, int | None]:
    """The looks a quick comparison's readings are read at: no campaign settles which of its versions came late."""
    looks = one.bundle.reading_scope.looks
    return (None, 1) if looks is None else (looks.planned, looks.taken)


def _mark_inside_the_margin(bundle: AnalysisContextBundle) -> None:
    """Read each comparison a campaign is decided on against the margin accepted on it, by the margin's own test, and hold
    what it shows where every page and gate reads it: ``equivalent`` for one called neither better nor worse, and
    ``FamilyComparison.within_margin`` beside a call that it is worse. So a drop that is inside passes a build whatever
    its size, and one row has one word.

    Each is read at the part of the 5% this look may spend, as its call is: read at 5% every time, a drop as big as the
    margin would be let through far more often than 1 time in 20. The pass rate is read against the drop the aspect accepts,
    where it accepts one, as a change's row reads it (:func:`~threetears.evals.analysis.floors.margin_held`), and any other
    against its measure's margin, by its equivalence. A quick comparison marks its own, by the test its
    advice is read by. A comparison held for the trials the setup lost is left as it is: what they hide could as well be a
    drop past the margin."""
    accepts = bundle.declared is not None and bundle.declared.margin is not None
    looks = bundle.reading_scope.looks
    level = SIGNIFICANCE_ALPHA * (read_share(None, None) if looks is None else read_share(looks.planned, looks.taken))

    def inside(comparison: FamilyComparison) -> bool:
        control, arm = comparison.control.variant_key, comparison.contrast.variant_key
        if accepts and (comparison.reading == "trial" or comparison.whole_pass):
            rate = aspect_pass_rate(bundle, control, arm)
            here = rate is not None and rate.rig in (None, comparison.control.apparatus_class_id)
            return here and margin_held(bundle, control, arm)
        return comparison.equivalence_p_adjusted is not None and comparison.equivalence_p_adjusted < level

    def marked(one: FamilyComparison) -> FamilyComparison:
        if one.verdict not in ("regressed", "not_separated") or one.held_back == "lost" or not inside(one):
            return one
        if one.verdict == "regressed":
            return one.model_copy(update={"within_margin": True})
        return one.model_copy(update={"verdict": "equivalent", "not_separated_reason": None})

    _put_families(
        bundle,
        [
            family.model_copy(update={"comparisons": [marked(one) for one in family.comparisons]})
            if family.decided_by is not None
            else family
            for family in bundle.multiple_comparisons.families
        ],
    )


def _claim_nothing_of(bundle: AnalysisContextBundle, late: Collection[str]) -> None:
    """Hold no guardrail of a version that came late: a claim that it is no worse was in no count of looks. One it breached
    still warns."""
    held = {"decision": "undecided", "undecided_reason": LATE_COMPARISON}
    checks = [
        check.model_copy(update=held) if check.decision == "held" and check.contrast.variant_key in late else check
        for check in bundle.guardrails.checks
    ]
    bundle.guardrails = bundle.guardrails.model_copy(update={"checks": checks})
    hold_no_late(bundle.frontier.subjects, late)


def _pairs(versions: int) -> int:
    """How many pairs a choice compares its versions in."""
    return math.comb(versions, 2)


def _put_versions(bundle: AnalysisContextBundle, versions: VersionsCounted, *, shown: int | None = None) -> None:
    """Hold which versions the aspect counts, and in its evidence what no run of it says, where its results do not say it
    all (``shown``, how many of the counted ones hold a result here)."""
    if versions == VersionsCounted(counted=shown):
        return
    bundle.versions_counted = versions
    if bundle.evidence is not None and (versions.counted != shown or versions.late):
        named = {"counted": versions.counted, "late": versions.late}
        bundle.evidence = bundle.evidence.model_copy(update={"versions": input_digest(named)})


def _put_looks(bundle: AnalysisContextBundle, looks: Looks | None) -> None:
    """Hold ``looks`` as the aspect's, keeping the tests its readings are read by."""
    if looks is not None and (held := bundle.reading_scope.looks) is not None:
        looks = looks.model_copy(update={"tests": held.tests})
    bundle.reading_scope = bundle.reading_scope.model_copy(update={"looks": looks})


def _put_families(bundle: AnalysisContextBundle, families: list[ComparisonFamily]) -> None:
    """Hold ``families`` as what the aspect is decided on, and the tests its readings are now read by."""
    bundle.multiple_comparisons = bundle.multiple_comparisons.model_copy(update={"families": families})
    if (looks := bundle.reading_scope.looks) is not None:
        tests = aspect_tests(families, bundle.guardrails, bundle.floor_contrasts)
        bundle.reading_scope = bundle.reading_scope.model_copy(
            update={"looks": looks.model_copy(update={"tests": tests})}
        )


def assemble_aspects(
    campaign: EvalCampaign,
    *,
    storage: CampaignReadStore,
    insights_as_of: str | None = None,
    profile: HostProfile,
) -> list[AnalysisContextBundle]:
    """Assemble every aspect's bundle of a campaign, in its order: each aspect as :func:`assemble_context_bundle`
    assembles it, every row the campaign is decided on called together over every aspect
    (:func:`~threetears.evals.analysis.bundle.comparisons.called_together`), and every arm set up again read as one family
    over every aspect too (:func:`~threetears.evals.analysis.aa_check.aa_checks`).

    :param campaign: The campaign.
    :param storage: Eval storage — the read surface for runs, results, and insights.
    :param insights_as_of: The insight ledger's cutoff, as :func:`assemble_context_bundle` reads it.
    :param profile: The host whose vocabulary this reads.
    :return: The aspects' bundles, in the campaign's order.
    """
    assembled = [
        _assembled(campaign, aspect=aspect.label, storage=storage, insights_as_of=insights_as_of, profile=profile)
        for aspect in campaign.aspects
    ]
    _call_together(campaign, assembled)
    return [one.bundle for one in assembled]


def _with_shortfall(summaries: list[RunSummary], runs: Sequence[EvalRun], paused: Collection[str]) -> list[RunSummary]:
    """The run summaries, each with how many results it was launched to produce and how many are missing, where a run of
    them did not finish; as they are where every run did. What a taken-up run (``paused``) left undone a later launch
    ran, so it was launched, as it turned out, for what it delivered."""
    if all(run.status == "completed" or run.id in paused for run in runs):
        return summaries
    counted: list[RunSummary] = []
    for summary, run in zip(summaries, runs, strict=True):
        if (record := run.completeness) is not None:
            delivered = record.measured_cells
            planned = delivered if run.id in paused else max(record.expected_cells, delivered)
            summary = summary.model_copy(update={"n_planned": planned, "n_missing": planned - delivered})
        counted.append(summary)
    return counted


def _assembled(
    campaign: EvalCampaign,
    *,
    aspect: str | None,
    storage: CampaignReadStore,
    insights_as_of: str | None,
    profile: HostProfile,
) -> _Assembled:
    """One aspect's bundle, as :func:`assemble_context_bundle` documents it, with what its campaign's aspects are then read
    together by."""
    view = aspect_view(campaign, aspect)
    declared = view.declared
    declared_design = declared.design if declared is not None else None
    scope_id = view.scope_id
    # Resolve member runs, keeping an honest record of what did not resolve and what
    # was deliberately excluded — two different facts, kept in two different lists.
    #
    # One batch read, with the host's listing elisions: the bundle holds every member run at once
    # and reads none of what a host declares a listing may leave out — the elided runs carry the
    # mark that makes the one reader of it refuse.
    # A run that has left is read with them, for its version alone: the campaign counts every one it ever launched.
    left = sorted({change.run_id for change in view.membership} - set(view.run_ids))
    stored = {
        run.id: run
        for run in storage.load_eval_runs([*view.run_ids, *left], scope_id, elide_payload=profile.listing_elisions)
    }
    loaded = {run_id: run for run_id, run in stored.items() if run_id not in left}
    resolved: list[EvalRun] = []
    unresolved: list[str] = []
    archived: list[str] = []
    for run_id in view.run_ids:
        run = loaded.get(run_id)
        if run is None:
            unresolved.append(run_id)
        elif run.archived:
            archived.append(run_id)
        else:
            resolved.append(run)

    # Deterministic input order → deterministic lens output → stable fingerprint.
    runs = sorted(resolved, key=lambda r: (r.created_at, r.id))
    # Every template the member runs ran, read once: the revision refusal, the judges' criteria and the trials all
    # read them.
    templates = {
        template.id: template
        for template in storage.load_templates(sorted({run.template_id for run in runs if run.template_id}), scope_id)
    }
    # Before anything pools them: runs of two revisions of one template are two datasets (`revisions`), and the cell
    # algebra below has no coordinate that would keep them apart.
    refuse_pooled_revisions((run.template_id for run in runs), templates.get, what=f"campaign {view.name!r}")
    # When the campaign's design froze: its earliest member run, archived ones included.
    first_run_at = min((run.created_at for run in loaded.values()), default=None)
    # An arm set up again on purpose (a replicate above 1) is read against its first set-up by the A/A check alone:
    # pooled into the arm it would split it over two rigs, which leaves the arm no reading, so every lens below reads
    # the first set-ups and the check reads the rest (`aa_checks`).
    # Every resolved member is listed as one (the bundle's `run_ids`), the second set-ups too, so whoever counts a
    # campaign's runs counts every run it holds.
    member_ids = [run.id for run in runs]
    again = [run for run in runs if replicate_of(run.apparatus_settings) > 1]
    runs = [run for run in runs if replicate_of(run.apparatus_settings) == 1]
    # Before any lens reads a descriptor: each host measure is read as its runs were launched to read it, not as
    # whoever reads the campaign now declares it, so every lens below reads one set of declarations.
    profile, launch_declarations = _as_launched(runs, profile)
    run_ids = [run.id for run in runs]
    known_run_ids = set(run_ids)

    declared_control = resolve_control_arm(declared.control if declared is not None else None)
    # The archived members' results are read only when a declared control might have been curated out (below), and
    # then in the same call as the resolved members': one read of results however many runs the campaign holds.
    read_archived = bool(declared_control.variant_keys and archived)
    every_result: dict[str, list[ResultView]] = {
        run_id: [] for run_id in (*run_ids, *(archived if read_archived else ()), *(run.id for run in again))
    }
    # Held to the read tier's budget before any result is read, as the aggregates are: the bundle holds every result it
    # reads at once, so past its budget it is refused, never assembled in part. The estimate is each run's matrix, off
    # the batch read above; no further read is made to refuse.
    read_runs = [loaded[run_id] for run_id in every_result]
    hold_to_read_budget(_BUNDLE_LENS, scope_id, read_runs, budget=read_tier.BUNDLE_READ_BUDGET, how=_NARROW_THE_BUNDLE)
    # As readings: every fold below reads figures, never the judge's prose, a world's event log or a kind's payload,
    # which are most of a result's bytes. The trials the bundle keeps are read whole, below, for their prose.
    returned = 0
    # Each result's evidence is digested as the store returned it, before any lens reads or rewrites it: the bundle's
    # fingerprint is over what was read, never over what is computed from it (`bundle.evidence`).
    read = ResultsDigest()
    for result in storage.iter_result_readings(list(every_result), scope_id):
        returned += 1
        if result.eval_run_id in every_result:
            every_result[result.eval_run_id].append(result)
            read.add(result)
    # The safety net: results their runs' matrices did not promise (a run that wrote past its matrix and recorded no
    # completeness) are not assembled past the budget either.
    hold_to_read_budget(
        _BUNDLE_LENS,
        scope_id,
        read_runs,
        budget=read_tier.BUNDLE_READ_BUDGET,
        how=_NARROW_THE_BUNDLE,
        returned=returned,
    )
    # When the aspect's readings could first be seen: the first stored result of the runs it reads, never a run's
    # creation, nor when the campaign holding them was declared. A criterion set after it (the aspect, its control,
    # margin, bars or floors) is named in `reading_scope.late_criteria`; one set before it reads as pre-registered,
    # however old the runs are.
    first_result_at, untimed_results = _first_result_at(
        [result.scored_at for run_id in run_ids for result in every_result[run_id]]
    )
    results_by_run: dict[str, list[ResultView]] = {
        run_id: sorted(every_result[run_id], key=lambda r: r.id) for run_id in (*run_ids, *(run.id for run in again))
    }
    # Before anything reads them: a classifier's failure is a miss in every rate, not absent from them all.
    results_by_run = failures_as_misses(results_by_run)
    # Before anything reads them either: latency read under concurrency is left out of every lens, never
    # compared as if it were clean (#701). Which results lost it is kept for the one line that says so.
    contended_ids = {
        result.id
        for result in withheld_latency(
            (result for run_results in results_by_run.values() for result in run_results), profile.measures
        )
    }
    results_by_run = {
        run_id: withhold_contended_latency(run_results, profile.measures)
        for run_id, run_results in results_by_run.items()
    }
    # The runs set up again keep their results apart, read as the first set-ups' are, by the A/A check alone.
    again_results = {run.id: results_by_run.pop(run.id) for run in again}
    results = [result for run in runs for result in results_by_run[run.id]]

    # ``archived_run_ids=None`` is true here, not a default: archived members were removed
    # above, so ``runs`` is the whole corpus these surfaces read and none of it is archived.
    projection = project_score_records(
        runs, results, known_run_ids=known_run_ids, archived_run_ids=None, profile=profile
    )
    budget = compute_program_budget(runs, results)
    # What the campaign was not tuning, read once and shared by all three surfaces that
    # disclose it — the coverage map (where most findings are formed), the divergences, and
    # the campaign-wide scan that answers even when neither of those exists.
    apparatus_levels = read_apparatus_levels(runs, results_by_run, profile=profile)
    # What each host measure counted is the instrument's, so where the runs were not all read under one definition it
    # is a dimension of the rig, read here once for every reader of the rig below: the cells (runs under two
    # definitions are under two rigs, and a run holding host measures that recorded none is under a rig of its own,
    # #1187: an unrecorded coordinate matches nothing), the confound scans, the coverage rows, the divergences and the
    # factor aliasing. Absent where the runs all say one thing, so such a campaign's every id is what it was.
    if definition_levels := measure_definition_levels(runs, results_by_run):
        if MEASURE_DEFINITIONS_DIMENSION in apparatus_levels:
            raise ValueError(
                f"the host declares an apparatus dimension named {MEASURE_DEFINITIONS_DIMENSION}, the name the "
                "package reads a run's measure definitions under"
            )
        apparatus_levels[MEASURE_DEFINITIONS_DIMENSION] = definition_levels
    # Derived before the lenses, because it decides which runs each of them compares: the keys that name the
    # declared control's arm under this build — the stored key, which cells stamped under its predicate carry
    # for good, and the key its lever map re-keys to under this one. `campaign_design` matches them against
    # the arms and is the only place that does: every lens below reads its answer (`design.control_arm`),
    # never `declared.control`, so no two of them can disagree about which cell is the control.
    # Read only when a declared control might have been curated out, and only over the archived
    # set: "the runs carrying your control were archived" and "nothing ever ran it" are different
    # operator actions, and the archived runs' results are the only place the difference lives.
    # Every other path pays nothing for the distinction.
    archived_control_variants: set[str] = set()
    if read_archived:
        for run_id in archived:
            archived_key = variant_key_of_run(sorted(every_result[run_id], key=lambda r: r.id))
            if archived_key is not None:
                archived_control_variants.add(archived_key)
    # One answer, shared by every lens, to "did a resolved surface move on its own" — the design's
    # contrasts, the coverage rows and their confounds, and the divergences all ask it over their
    # own cohorts, and two lenses answering it separately could disagree about one surface.
    folds = SurfaceFolds(runs, results_by_run, profile=profile)
    arms = group_runs_by_arm(runs, results_by_run, profile=profile)
    # Every mechanism a lens compares across levels, read once so the coverage rows, the divergences
    # and the arm readings report one set of values.
    mechanisms = mechanism_observations(results, profile=profile)
    # Which model answered each result's candidate calls, read once so every lens that names the served
    # model as a confound and the per-arm readings agree about it.
    served = served_models(results, attested_served_models(runs))
    design = campaign_design(
        runs,
        declared_control,
        results_by_run=results_by_run,
        arms=arms,
        archived_control_variants=archived_control_variants,
        has_unresolved_members=bool(unresolved),
        folds=folds,
        declared_axes=declared_axis_ids(declared_design),
        profile=profile,
    )
    design = design_with_mechanism_confounds(design, results_by_run, mechanisms, served=served, profile=profile)
    # Built before the run summaries, because `RunSummary.config` names the levers this map
    # names. Both read `effective_config`, so without that the two disagreed the moment the
    # registry became the vocabulary: a summary would carry every contestant property the host
    # declares — ten content hashes apiece, each stamped `overridden`, telling the design lens
    # that every run departed from ten things it never touched.
    coverage = coverage_map(
        runs,
        projection.records,
        apparatus_levels,
        design,
        results_by_run,
        declared_design,
        folds=folds,
        observations=mechanisms,
        served=served,
        arms=arms,
        profile=profile,
    )
    reportable = {entry.name for entry in coverage}
    axes = declared_axis_ids(declared_design)
    aliasing = factor_aliasing(
        run_ids, read_lever_levels(runs, results_by_run, profile=profile, declared_axes=axes), apparatus_levels
    )

    # The cell algebra, over observations rather than runs. Independent of `design`, which is
    # the point: a cell is what pools, and pooling must not depend on whether anyone designated
    # a control.
    # A run set up again on purpose (a replicate above 1) is a class of its own; every other run keeps its class.
    apparatus_classes = classify_apparatus(
        runs, apparatus_levels, read_unconfounded_levels(runs, results_by_run, profile=profile)
    )
    observations, variant_index = observations_of(
        runs, results_by_run, apparatus_classes, scope_id=scope_id, profile=profile
    )
    # One arm's observations under one rig stay one cell only while one candidate model answered them all: a served
    # model that changed between runs, or that some responses did not name, classes them apart before anything pools
    # (owner, 2026-10-23: a silent served model never joins a cell, nor another silent run's).
    observations, classes = split_on_served_model(
        observations,
        {c.apparatus_class_id: c for c in apparatus_classes.values()},
        {result_id: served_level(reading) for result_id, reading in served.items()},
    )
    variant_index = name_arms(variant_index, observations, folds, run_ids)
    # Each arm as the host displays its levels, which orders the decision surface's arms below: never by a name the
    # declaration gives a level, which is presentation (LEVEL_PRESENTATION_FIELDS) and so moves no fingerprinted order.
    displayed = arm_names(variant_index)
    variant_index = declared_level_names(variant_index, declared_design)
    cells, refused_merges, next_experiments = pool_observations(observations, classes)
    # Each split class's rig, so a cell split on the answering model is still read against the control under its rig.
    rigs = {cell.apparatus_class_id: rig_of(cell) for cell in cells if cell.rig_class_id is not None}
    # Capped like the divergences, keeping the entries that bear on the most evidence: a refusal by the
    # observations its two cells hold, a recording by the observations it would add.
    held = {(cell.variant_key, cell.apparatus_class_id): cell.n_observations for cell in cells}
    refused_merges, refused_merges_omitted = capped(
        refused_merges,
        MAX_REFUSED_MERGES,
        weight=lambda merge: sum(held.get((merge.variant_key, class_id), 0) for class_id in merge.apparatus_class_ids),
    )
    next_experiments, next_experiments_omitted = capped(
        next_experiments,
        MAX_NEXT_EXPERIMENTS,
        weight=lambda entry: entry.n_observations_if_recorded - entry.n_observations_now,
    )

    # Only the runs that RESOLVED a span contribute, exactly as runs_compare's do: a run
    # that produced nothing cannot say when it was measured, and letting that absence count
    # would report a difference on the strength of what one run could not say.
    # Sorted once, here, so the bundle's structured spans and the sentence rendered from them
    # are the same list read twice rather than two orderings of one fact.
    windows = sorted(
        (window for run in runs if (window := measurement_window(run.id, results_by_run[run.id])) is not None),
        key=lambda w: (w.start, w.end, w.run_id),
    )

    # The cutoff first, then retraction over what survives it: an insight the generation could not
    # have read is not one it was spared, so it is neither carried nor named as retracted.
    ledger = [
        insight
        for insight in storage.query_insights(scope_id, subject_id=view.subject_id)
        if insights_as_of is None or insight.observed_at < insights_as_of
    ]
    # Every minting analysis the ledger names, asked about in one read.
    standing = storage.analyses_archived(
        sorted({insight.source_analysis_id for insight in ledger if insight.source_analysis_id}), scope_id
    )
    retracted = retracted_insights(ledger, standing.get)
    prior_insights, prior_insights_omitted = carried_insights(
        [insight for insight in ledger if insight.id not in retracted]
    )

    # The checks the aspect's design says a pass is made of: the frontier's pass^k holds an attempt to them, as every
    # count and comparison of passes below does.
    pass_checks = declared_pass_checks(declared)
    # Which of them apply to each case, decided once over every arm and set-up the aspect reads, and handed to
    # every count and comparison: an arm asked alone could not see a check it is missing.
    every_trial = [*results, *(result for run in again for result in again_results[run.id])]
    case_checks = case_pass_checks(
        every_trial, catalog=measure_catalog_of(every_trial, profile.measures), pass_checks=pass_checks
    )
    # What each case was read on, checks and scores alike, over the same trials: what a comparison, a guardrail and a bar
    # read an arm's unread trials by, its failed ones among them.
    applying = case_readings(every_trial)
    # The campaign's effective bar on the measure the frontier ranks on, or why it takes none.
    frontier_bar, frontier_bar_withheld = read_frontier_bar(view.behavior, declared_design, profile=profile)
    # Ratings are read once, because the agreement and the prediction-powered estimates both pair them with the
    # judge (#598): the members' per run, in run order, then any in the scope labelling an output a member's judge
    # scored (#628), so the unpaired list is deterministic for the fingerprint.
    ratings = judged_ratings(storage, scope_id, runs, results)
    # The judges' tiers, decided before anything judged is read: the frontier's verdict on a judged pass^k names the
    # tier it stands on (#679), and every judged reading below carries one. A judge the campaign's own evidence
    # leaves undetermined reads its tier from the stored profile of that very judge and criterion when the profile
    # decides one (#628); the entry names the profile, so the tier is never presented as the campaign's own, and the
    # profile's identity is in the fingerprint's pre-image with it.
    unit_ratings = judged_unit_ratings(storage, scope_id, results)
    tiers = judges_tiers(
        storage, scope_id, runs, results, ratings=ratings, unit_ratings=unit_ratings, templates=templates
    )
    # Each claim criterion's judge check: the latest closed read over the campaign of the criterion its grades were
    # made under, read once; the reads it stands on are in the fingerprint's pre-image, as a consulted profile is.
    # Asked only where a member run's template declares a claim criterion: a bundle grading no claims has no judge of
    # claims to check, and keeps its reads.
    claim_reads = (
        _checked_claim_reads(storage.query_claim_reads(scope_id, campaign_id=campaign.id), results)
        if any(template.claim_criteria for template in templates.values())
        else []
    )
    person_scores = person_scores_by_result(ratings, results)
    paused = taken_up(campaign.created_by, runs, results)
    control = design.control_arm.variant_key if design.control_arm is not None else None
    results_by_cell = group_results_by_cell(cells, results)
    # How often the aspect's test was looked at, and the plan in force: a plan declared after the first look is none.
    launched = version_runs(
        stored.values(), every_result, view.membership, held=view.run_ids, paused=paused, profile=profile
    )
    looked = aspect_looks(
        runs,
        results_by_cell,
        control=control,
        planned=declared_design.planned_looks if declared_design is not None else None,
        declared_at=declared.declared_at if declared is not None else None,
        membership=view.membership,
        plannable=campaign.looks_rule is not None,
        unread=[run for run in launched if not run.read],
        unresolved=bool(unresolved),
    )
    looks = looked.over()
    planned_looks = (
        looks.planned if looks is not None else declared_design.planned_looks if declared_design is not None else None
    )
    reread_order = bet_places(campaign.created_by, runs, results, planned_looks=planned_looks)
    waiting = frozenset(run.version for run in launched if run.read and run.unfinished)
    # A quick comparison's bets hold at every read, so nothing of one waits for a run to finish but a guardrail that is a
    # count: a case nobody has run yet could be the one that breaches it.
    unfinished = waiting if reread_order is None else frozenset()
    bundle = AnalysisContextBundle(
        campaign_id=view.campaign_id,
        aspect=view.aspect,
        short_name=view.short_name,
        definition=_definition(runs, templates),
        goal_check_names=_check_names(runs, templates),
        stratum_names=_stratum_names(runs, templates),
        subject_id=view.subject_id,
        subject_kind=view.subject_kind,
        behavior=view.behavior,
        template_id=view.template_id,
        scope_id=scope_id,
        run_ids=member_ids,
        unresolved_run_ids=unresolved,
        archived_run_ids=archived,
        model_versions=model_versions(runs, projection.records),
        window=derive_window([run.created_at for run in runs]),
        run_summaries=_with_shortfall(
            [digest_run(run, results_by_run[run.id], reportable, profile=profile) for run in runs], runs, paused
        ),
        # WITH the results, because the pinned-role badge reads result-level declarations
        # (``judge_config_ids`` is observed ACROSS a run's results, not declared on the run).
        # Called without them, this surface was blind to exactly the difference a judge A/B is
        # made of while the bundle beside it reported that difference from the same readers.
        comparison=compute_comparison_sets(runs, results=results, profile=profile),
        # pass^k at the behavior's declared threshold (#642), recorded on the frontier beside every figure,
        # and ranked against the campaign's bar on pass^k when it declares one (#679). Archived members were
        # removed before this point, so no archived set is passed (#670).
        frontier=compute_frontier(
            runs,
            results,
            bar=frontier_bar,
            known_run_ids=known_run_ids,
            archived_run_ids=None,
            rubric_threshold=profile.bars.pass_threshold(view.behavior),
            pass_checks=pass_checks,
            case_checks=case_checks,
            profile=profile,
            tiers=tiers,
            # The boundary pillar: each contestant's guardrail dimensions held against the campaign's control arm,
            # at the margins it declares, by the rule the bundle's guardrails are decided by (#613).
            control_variant_key=control,
            earlier_control=design.earlier_control,
            unfinished=unfinished,
            guardrail_margins=(
                {entry.dimension: entry.margin for entry in declared_design.guardrail_margins}
                if declared_design is not None
                else None
            ),
        ),
        frontier_bar_withheld=frontier_bar_withheld,
        telemetry=telemetry_rollup(runs, results, budget, profile=profile),
        coverage=coverage,
        declared=declared,
        design=design,
        # A run that did not finish is still IN every aggregate above — archiving is what
        # removes a run, and a cancelled run that nobody archived stays pooled. Naming them
        # here is what lets the writer say a partial arm is partial instead of reading its
        # truncated case count as a real one.
        # A quick-path comparison's launch that stopped is taken up once a later launch has run every cell it never
        # recorded (:func:`~threetears.evals.analysis.bundle.trials.taken_up`): it is not unfinished, and the reading
        # opens on the newest launch's ending. What it delivered short of its matrix is still said (``short_runs``).
        incomplete_runs={run.id: str(run.status) for run in runs if run.status != "completed" and run.id not in paused},
        # Status cannot answer how much of the matrix a run delivered: a run that reaches the
        # end of its loop stamps ``completed`` whatever its cells produced, so the shortfall is
        # read off the completeness record instead. Rendered through the shared helper so this
        # bundle and every run-level surface say the same sentence about the same run.
        short_runs={
            run.id: disclosure for run in runs if (disclosure := completeness_disclosure(run.completeness)) is not None
        },
        # Absence is not zero. The helper above returns None both for a run that delivered
        # everything and for one carrying no record at all, so the second case is named here
        # rather than folded into the first — reporting unknown as complete is the same error
        # one layer down.
        completeness_unknown_run_ids=[run.id for run in runs if run.completeness is None],
        short_cells=short_cells(cells, declared_design),
        held_fixed_reading=held_fixed_reading(runs, declared_design),
        # When each run was measured, as data: a fact, never a reason to read runs apart.
        measurement_windows=windows,
        launch_disclosure=_launch_disclosure(runs),
        model_identity_disclosure=" ".join(
            said
            for said in (
                model_identity_disclosure(unconfirmed_model_identities(runs, results)),
                served_attestation_disclosure(runs),
            )
            if said
        )
        or None,
        request_settings_disclosure=request_settings_disclosure(request_settings_readings(runs, results)),
        # Scanned over every resolved run, not over a lever's cohort. A campaign that swept
        # nothing has an empty coverage map and no divergences, and both confound-bearing
        # lenses iterate levers — so without this, a campaign whose template changed
        # underneath it reports that fact nowhere at all.
        apparatus_confounds=apparatus_confounds(run_ids, apparatus_levels, profile=profile),
        aliased_factors=aliasing[0],
        unexercised_factors=unexercised_factors(runs, results_by_run, arms, profile=profile, declared_axes=axes),
        factor_pairs=aliasing[1],
        declared_crossing=declared_crossing(declared_design, runs, results_by_run, profile=profile),
        arm_mechanisms=arm_mechanisms(arms, results_by_run, mechanisms),
        arm_served_models=arm_served_models(arms, results_by_run, served),
        arm_production_footings=arm_production_footings(arms, results_by_run, profile=profile),
        cells=cells,
        variant_index=variant_index,
        refused_merges=refused_merges,
        refused_merges_omitted=refused_merges_omitted,
        next_experiments=next_experiments,
        next_experiments_omitted=next_experiments_omitted,
        host_declarations_digest=host_declarations_digest(profile),
        # Read off the projection rather than the campaign, because the campaign states ONE
        # subject and this check exists to catch the case where the observations disagree with
        # that — a rename mid-campaign, or two subjects collided onto one key.
        subject_key_instabilities=subject_key_instabilities(
            (record.subject_id, record.subject_label) for record in projection.records
        ),
        prior_insights=prior_insights,
        prior_insights_omitted=prior_insights_omitted,
        retracted_insights=retracted,
        # Over the resolved members only, like every other lens: a rating of an archived run's result
        # calibrates a judge the bundle does not otherwise read — unless it labels an output a member's judge
        # scored (#628), which `judged_ratings` reads too.
        judge_agreement=judge_agreement(ratings, results),
        unit_judge_agreement=unit_judge_agreement(unit_ratings, results) if unit_ratings else None,
    )
    # The judge's reliability, before anything judged is summarised: every judged reading carries the
    # tier these two agreements decide for the judges that served it.
    bundle.judge_self_agreement = judge_self_agreement(results)
    bundle.judge_evidence_tiers = tiers
    bundle.inter_judge_agreement = inter_judge_agreement(results)
    bundle.judge_drift = judge_drift(results)
    bundle.judge_change = judge_change(runs, results_by_run)
    bundle.goal_check_proofs = goal_check_proofs_of(runs, results)
    # Judged quality and the bars, per cell. Both read the cell algebra's own grouping, so every
    # per-arm number here describes observations the bundle already calls one arm, and neither
    # enters `measures` or the catalog: judged dimensions stay off the ranking surface, and are
    # carried here so that staying off it is not read as never having been measured.
    bundle.cost_unmeasured_cells, bundle.cost_unmeasured = cost_unmeasured(results_by_cell)
    by_arm: dict[str, list[ResultView]] = {}
    for (variant_key, _), members in results_by_cell.items():
        by_arm.setdefault(variant_key, []).extend(members)
    bundle.negative_values = negative_values_of(by_arm, profile=profile)
    for negative in bundle.negative_values:
        log.warning(
            "campaign %s, aspect %s: %d result(s) of arm %s recorded a negative value on %s, a measure declared "
            "non-negative (a host bug); its intervals are drawn at 0. Result ids%s: %s",
            bundle.campaign_id,
            bundle.aspect,
            negative.n_results,
            negative.variant_key,
            negative.measure,
            f" (first {len(negative.result_ids)})" if negative.n_results > len(negative.result_ids) else "",
            ", ".join(negative.result_ids),
        )
    bundle.latency_contended_cells, bundle.latency_contended = contended_latency_cells(
        results_by_cell,
        contended_ids,
        declared=declared_design is not None and declared_design.measure_latency,
    )
    bundle.judged_measures = [
        measure.model_copy(
            update={
                "second_judges": [
                    row for row in bundle.inter_judge_agreement.dimensions if row.rubric_dim == measure.name
                ]
            }
        )
        for measure in judged_measures(
            projection.records,
            results_by_cell,
            declared_design,
            tiers=bundle.judge_evidence_tiers,
            person_scores=person_scores,
            claim_units=_claim_units(runs, templates),
            registry=profile.measures,
            claim_checks={read.criterion: _claim_check(read) for read in claim_reads},
        )
    ]
    bundle.bar_adjudications = bar_adjudications(
        view.behavior,
        declared_design,
        results_by_cell,
        projection.records,
        tiers=bundle.judge_evidence_tiers,
        frontier_bar=frontier_bar,
        profile=profile,
        applying=applying,
        projected=projected_readings(projection.records),
        unanswered=unanswered_cases(every_trial),
    )
    bundle.verdict_order = verdict_order(bundle.bar_adjudications, view.aspect, declared)
    # One rule across the campaign: every aspect names a lever alike, by the first of the campaign's declared axes to
    # store a name for it, in aspect order, else as the host declares it.
    bundle.lever_names = _lever_names(
        bundle, [aspect.design for aspect in campaign.aspects if aspect.design is not None], profile=profile
    )
    bundle.lever_facts = _lever_facts(bundle, runs, profile=profile)
    bundle.unreported_names = {
        name: descriptor.reader_name
        for name in (observed_name(one) for one in bundle.telemetry.measures.unreported_observations)
        if (descriptor := describe_measure(name, profile.measures)).reader_name
    }
    # The decision surface, over the same grouping and the same population the bars were read over,
    # and before the catalog: its collections are measure collections like any other here, so the
    # catalog has to describe their names too. Laid out in the surface's one row order (the control as
    # the reference, then the arms by name), which the writer reads and the frozen surface keeps.
    names = displayed
    case_facts = storage.load_case_strata(sorted({result.test_case_id for result in results}), scope_id)
    case_strata = {case.id: case.stratum for case in case_facts}
    case_names = {case.id: case.name for case in case_facts if case.name}
    bundle.cell_measures = cell_measures(
        cells,
        results_by_cell,
        bundle.judged_measures,
        # Each cell again per kind of case, over the same grouping, population and tiers — read only for
        # the cases the results name, and only their strata.
        strata=cell_strata(
            results_by_cell,
            case_strata,
            projection.records,
            declared_design,
            tiers=bundle.judge_evidence_tiers,
            profile=profile,
            person_scores=person_scores,
        ),
        short_runs=bundle.short_runs,
        incomplete_runs=bundle.incomplete_runs,
        profile=profile,
        control=control,
        names=names,
    )
    bundle.all_failed_cells, bundle.all_failed = all_failed(
        bundle.cell_measures,
        # A cell whose every candidate failure was its own code raising is said so, never as its model's refusal.
        code_raised={
            key
            for key, members in results_by_cell.items()
            if (failed := [result for result in members if result.candidate_error])
            and all(result.candidate_code_raised for result in failed)
        },
    )
    # The time axis, over the same algebra the decision surface was just read with, and before the catalog
    # for the same reason: its cells are measure collections the catalog has to describe.
    bundle.time_axis, bundle.time_axis_withheld = time_axis(
        runs,
        results_by_run,
        observations,
        classes,
        projection.records,
        declared_design,
        tiers=bundle.judge_evidence_tiers,
        short_runs=bundle.short_runs,
        incomplete_runs=bundle.incomplete_runs,
        profile=profile,
        control=control,
        earlier_control=design.earlier_control,
        names=names,
    )
    # A campaign of judge-kind results only: the judge under test is the subject and the only role billed, so its
    # spend is the arm's own and not spend on measuring it. Decided from the results' candidate_kind, as the cost
    # measure is; a mixed campaign keeps the measuring-spend label.
    judge_kind = bool(results) and all(result.candidate_kind == JUDGE_KIND for result in results)
    bundle.measure_catalog = measure_catalog(bundle, profile=profile, judge_kind=judge_kind)
    # What a trial is held to, once for every reader below: the contrasts, the A/A check, the exclusions and the census.
    standard = PassStandard(
        threshold=profile.bars.pass_threshold(view.behavior),
        catalog=bundle.measure_catalog,
        pass_checks=pass_checks,
        case_checks=case_checks,
        case_readings=applying,
    )
    bundle.run_margins, bundle.run_margins_withheld = _run_margins(runs)
    bundle.launch_declarations = launch_declarations
    # After the catalog, which says each measure's better direction and axis: a family is the readings a
    # question's axes name, and a reading with no better end has no verdict to correct.
    # What the aspect is decided on: settled by what was declared and what it grades, before any figure is read.
    deciding = what_decides(declared, rated=holds_a_check(bundle), first_result_at=first_result_at)
    bundle.multiple_comparisons, bundle.guardrails, bundle.floor_contrasts, undecided = multiple_comparisons(
        view.aspect,
        declared,
        design,
        results_by_cell,
        projection.records,
        catalog=bundle.measure_catalog,
        measures_judged=bundle.judged_measures,
        observations=mechanisms,
        served=served,
        profile=profile,
        run_margins=bundle.run_margins,
        contended={
            key for key, members in results_by_cell.items() if any(result.id in contended_ids for result in members)
        },
        rigs=rigs,
        # The overall pass rate is compared on each trial as the scoreboard below reads it, by the same standard: in
        # the question's family when one is asked with a margin, and for the floors whatever the family holds.
        standard=standard,
        planned_looks=planned_looks,
        taken_looks=looks.taken if looks is not None else 1,
        # A quick-path comparison (filed by the quick path over runs of kinds only it launches, no arm observing a case
        # twice, and no plan of looks) reads its paired contrasts on a range by the mixture bet, over the cases in the
        # order the comparison observed them, launch by launch: the quick path continues one comparison by running only
        # the cases no launch reached and those appended, so a case run later is bet on after every case observed
        # before it, a stopped launch's included. Decided from stored facts alone,
        # so every reader of a stored comparison reads it alike, and no campaign a host files over the same runs, nor
        # any declaration, opts an engine campaign in.
        reread_order=reread_order,
        # Every family says how many of its cells ran again, the cut ones among them: a cut cell drawn afresh can lean
        # a reading where a slow answer is a wrong one, whatever reads it.
        redrawn=redrawn_cells(results),
        first_result_at=first_result_at,
        deciding=deciding,
        unfinished=waiting,
        unrun=trials_unrun(runs, launched, results_by_cell, continued=reread_order is not None),
    )
    pairs: list[AaPair] = []
    if again:
        pairs = aa_pairs(
            declared,
            control=design.control_arm.variant_key if design.control_arm is not None else None,
            first=runs,
            again=again,
            results_by_run={**results_by_run, **again_results},
            class_of_run={
                **{run_id: klass.apparatus_class_id for run_id, klass in apparatus_classes.items()},
                **{
                    run_id: klass.apparatus_class_id
                    for run_id, klass in classify_apparatus(
                        again,
                        read_apparatus_levels(again, again_results, profile=profile),
                        read_unconfounded_levels(again, again_results, profile=profile),
                    ).items()
                },
            },
            records=[
                *projection.records,
                *project_score_records(
                    again,
                    [result for run in again for result in again_results[run.id]],
                    known_run_ids={run.id for run in again},
                    archived_run_ids=None,
                    profile=profile,
                ).records,
            ],
            served={
                result_id: served_level(reading)
                for result_id, reading in served_models(
                    [*results, *(result for run in again for result in again_results[run.id])],
                    attested_served_models([*runs, *again]),
                ).items()
            },
            catalog=bundle.measure_catalog,
            measures_judged=bundle.judged_measures,
            profile=profile,
            run_margins=bundle.run_margins,
            standard=standard,
            deciding=deciding,
            unfinished=unfinished,
        )
    # The judge checked against itself, in the judge's own table only: each judged arm's re-score noise and each
    # paired judged contrast's share of it, filled last so no other section copies them.
    bundle.judged_measures, bundle.multiple_comparisons = with_rescore_noise(
        bundle.judged_measures, bundle.multiple_comparisons, results_by_cell, projection.records
    )
    # The tests its readings are read by, which a caveat on its looks quotes a measured rate for.
    if looks is not None:
        looks = looks.model_copy(
            update={
                "tests": aspect_tests(bundle.multiple_comparisons.families, bundle.guardrails, bundle.floor_contrasts)
            }
        )
    bundle.reading_scope = reading_scope(
        declared,
        bundle.measure_catalog,
        bundle.judged_measures,
        first_result_at=first_result_at,
        looks=looks,
        deciding=deciding if reread_order is None else None,
        results=results,
        standard=standard,
    ).model_copy(update={"untimed_results": untimed_results})
    # The design froze when the campaign's first run joined it (`update_campaign` refuses a design edit from then on).
    bundle.design_frozen_at = first_run_at
    bundle.first_result_at = first_result_at
    # Over the same grouping every per-arm read uses, so an arm's exclusions describe the trials its readings lost.
    bundle.exclusions = cell_arm_exclusions(results_by_cell, standard)
    bundle.differential_exclusions = differential_exclusions(bundle.exclusions, rigs=rigs)
    # Every trial and each arm's census of them, after the catalog, which names each check and says which scorers
    # are pass/fail: the countable half of the report, read off the same results every lens above read, each trial
    # lost or not as `trial_exclusion` (the one classification `exclusions` counts) says.
    census = trials_and_census(
        results,
        arm_order=[
            *([control] if control is not None else []),
            *sorted((key for key in names if key != control), key=lambda key: (names[key], key)),
        ],
        strata=case_strata,
        names=case_names,
        criteria=_criteria(runs, templates),
        standard=standard,
        load_judge_evidence=lambda result_ids: storage.load_judge_evidence(result_ids, scope_id),
        # Without the verbatim fields (a world's event log, a kind's payload), which no trial row shows.
        load_results=lambda result_ids: storage.load_eval_results(result_ids, scope_id, elide=VERBATIM_RESULT_FIELDS),
        rubric_scales={run.id: run.rubric_scales for run in runs},
        case_lists=[run.test_case_ids for run in runs],
    )
    bundle.scoreboard = census.scoreboard
    bundle.trials = census.trials
    bundle.trials_omitted = census.trials_omitted
    bundle.case_outcomes = census.case_outcomes
    bundle.case_lists_differ = census.case_lists_differ
    bundle.case_sets = sorted(
        {run.case_set for run in runs if run.case_set is not None}, key=lambda ref: (ref.name, ref.version)
    )
    bundle.package_version = package_version()
    # Divergences pair measures by unit, which only the catalog knows, so they are derived
    # after it — and from the same descriptors the writer will read, never a second lookup
    # that could disagree with what the bundle says a measure is.
    bundle.scope_divergences, bundle.whole_swings, bundle.divergences_omitted, divergence_count = scope_divergences(
        runs,
        results_by_run,
        bundle.measure_catalog,
        apparatus_levels,
        design,
        folds=folds,
        observations=mechanisms,
        served=served,
        profile=profile,
        declared_axes=axes,
    )
    bundle.divergences_tested, bundle.divergences_untested = divergence_count
    # Last, because it reads what both confound-bearing lenses actually emitted rather than
    # what they might have — a catalog built from the declaration would name dimensions no
    # lens reported, and a reader would take that as a claim the campaign made.
    bundle.confound_catalog = confound_catalog(bundle, profile=profile)
    bundle.claim_checks = [_claim_check(read) for read in claim_reads]
    # What all of the above was read from, and nothing it computed: the pre-image of the bundle's fingerprint.
    bundle.evidence = evidence_manifest(
        view,
        # As launched (`_as_launched`): the declarations every lens above read.
        profile=profile,
        host_declarations=bundle.host_declarations_digest,
        catalog=bundle.measure_catalog,
        runs=runs,
        archived_run_ids=archived,
        unresolved_run_ids=unresolved,
        results=read,
        cases=case_facts,
        ratings=ratings,
        unit_ratings=unit_ratings,
        tiers=tiers,
        # Every insight read as of the cutoff, before the cap on how many the bundle carries.
        insights=ledger,
        retracted_insights=retracted,
        claim_reads=claim_reads,
    )
    return _Assembled(bundle, pairs, undecided, launched, looked)


def _checked_claim_reads(reads: Sequence[ClaimRead], results: Sequence[ResultView]) -> list[ClaimRead]:
    """Each claim criterion's latest closed read, by criterion, among ``reads``, of the definition the campaign's grades
    of it were made under (a tally's ``criterion_fingerprint``): a read of another definition checked another judge.

    :param reads: The claim reads drawn over the campaign.
    :param results: The campaign's results.
    :return: One read per criterion with a closed read of its definition, by criterion.
    """
    graded = {
        (criterion, tally.criterion_fingerprint)
        for result in results
        for criterion, tally in result.claim_tallies.items()
    }
    latest: dict[str, ClaimRead] = {}
    for read in reads:
        if read.report is None or read.closed_at is None or (read.criterion, read.criterion_fingerprint) not in graded:
            continue
        held = latest.get(read.criterion)
        if held is None or (held.closed_at or "") < read.closed_at:
            latest[read.criterion] = read
    return [latest[criterion] for criterion in sorted(latest)]


def _claim_check(read: ClaimRead) -> ClaimCheckReading:
    """A closed claim read's check as a bundle carries it: what its check against people decided on each question it
    checked, and the arms its lean test read no rate on.

    :param read: A closed read.
    :return: Its check.
    :raises ValueError: The read is not closed.
    """
    if read.report is None or read.closed_at is None:
        raise ValueError(f"claim read {read.id!r} is not closed, so it has no check to read")
    return ClaimCheckReading(
        criterion=read.criterion,
        read_id=read.id,
        closed_at=read.closed_at,
        questions=[
            ClaimQuestionCheck(
                question=figures.question, result=figures.check.result, lean_untested=list(figures.lean_untested)
            )
            for figures in read.report.questions
            if figures.check is not None
        ],
    )


def _criteria(runs: Sequence[EvalRun], templates: Mapping[str, EvalTemplate]) -> dict[str, str]:
    """Each judged dimension's criterion as the member runs' templates word it, by dimension name.

    The words a trial shows beside the judge's score: what the judge was asked. A template that no longer resolves
    (absent from ``templates``) names no criterion, and a dimension two templates word differently keeps the first
    template's words, by id.
    """
    criteria: dict[str, str] = {}
    for template_id in sorted({run.template_id for run in runs if run.template_id}):
        template = templates.get(template_id)
        if template is None:
            continue
        for dimension in template.rubric:
            criteria.setdefault(dimension.name, dimension.description)
    return criteria


def _claim_units(runs: Sequence[EvalRun], templates: Mapping[str, EvalTemplate]) -> dict[str, str]:
    """What a page calls one unit of each claim criterion, as the member runs' templates name it
    (``EvalTemplate.claim_unit_names``), by criterion.

    Presentation only: a claim reading's reader name. A template that no longer resolves names nothing, and a
    criterion two templates name differently is absent, read as a ``unit``, rather than under a noun one template chose.
    """
    given: dict[str, set[str]] = {}
    for template_id in sorted({run.template_id for run in runs if run.template_id}):
        template = templates.get(template_id)
        if template is not None:
            for criterion, noun in template.claim_unit_names.items():
                given.setdefault(criterion, set()).add(noun)
    return {criterion: next(iter(nouns)) for criterion, nouns in given.items() if len(nouns) == 1}


def _check_names(runs: Sequence[EvalRun], templates: Mapping[str, EvalTemplate]) -> dict[str, str]:
    """Each goal check's display name as the member runs' templates declare it, by the check's expression.

    A template that no longer resolves names nothing, and a check no template names is absent, printed as a goal check
    (``AnalysisContextBundle.named_checks``). A check two templates name differently is absent too, so it prints as a
    goal check rather than under a name one template chose, and the warning log names the check and each template's name for it: picking one would print a
    name the other template's author never gave it.
    """
    given: dict[str, dict[str, str]] = {}
    for template_id in sorted({run.template_id for run in runs if run.template_id}):
        template = templates.get(template_id)
        if template is None:
            continue
        for check, name in template.goal_check_names.items():
            given.setdefault(check, {})[template_id] = name
    names: dict[str, str] = {}
    for check, by_template in given.items():
        if len(set(by_template.values())) == 1:
            names[check] = next(iter(by_template.values()))
        else:
            log.warning(
                "eval.check_names_differ check=%r names=%s: printed as a goal check until its templates name it alike",
                check,
                ", ".join(f"{template_id}={name!r}" for template_id, name in sorted(by_template.items())),
            )
    return names


def _lever_names(
    bundle: AnalysisContextBundle, designs: Sequence[AspectDesign], *, profile: HostProfile
) -> dict[str, str]:
    """What every page calls each lever the bundle names, by id (:attr:`AnalysisContextBundle.lever_names`).

    The levers are those a page can name off the bundle: each arm's lever map, the coverage rows, the production
    footings, the factors no comparison exercised, and the factors the aliasing read and the pair scan name. Each is
    named by the one rule across the campaign (:func:`~threetears.evals.kernel.declaration.lever_names_of`): as the
    first of the campaign's declared axes to store a name for it stores it, in aspect order, else as the host declares
    it; a lever neither names is left out, and a page reads its id as words. So every aspect of a campaign names a
    lever alike, whichever aspect declares it, and the campaign bundle's names are each aspect's
    (:attr:`~threetears.evals.analysis.campaign_bundle.CampaignBundle.lever_names`).

    :param bundle: The bundle, assembled but for its lever names.
    :param designs: Every declared design of the bundle's campaign, in aspect order.
    :param profile: The host it was assembled under.
    :return: Lever id to reader name, sorted by id.
    """
    levers = {lever for entry in bundle.variant_index for lever in entry.levers}
    levers |= {row.name for row in bundle.coverage}
    levers |= {factor.factor for factor in bundle.unexercised_factors}
    # The factors the aliasing read and the pair scan name, which a page words with their names.
    levers |= {factor for group in bundle.aliased_factors for factor in group.factors}
    levers |= set(bundle.factor_pairs.factors) if bundle.factor_pairs is not None else set()
    levers |= {
        name
        for pooled in bundle.arm_production_footings.values()
        for footing in pooled.runs.values()
        if footing is not None
        for name in (*footing.moved, *footing.unchecked)
    }
    return lever_names_of(levers, designs, profile)


def _lever_facts(
    bundle: AnalysisContextBundle, runs: Sequence[EvalRun], *, profile: HostProfile
) -> dict[str, LeverFacts]:
    """What a page says of a lever's levels that their displays cannot (:attr:`AnalysisContextBundle.lever_facts`).

    A cut level's whole text is kept for a lever the arms differ on alone: a level every arm shares explains no
    difference, and a prompt's whole text beside every bundle would outweigh the evidence. It is read off
    the runs' frozen overlays, and kept under the hash the index joins the level on, so a text is never shown for
    another level.

    :param bundle: The bundle, assembled but for its lever facts.
    :param runs: Its member runs.
    :param profile: The host it was assembled under.
    :return: Lever id to its facts, sorted by id; a lever with none is left out.
    """
    levels: dict[str, set[str]] = {}
    for entry in bundle.variant_index:
        for lever, level in entry.levers.items():
            levels.setdefault(lever, set()).add(level.content_hash)
    texts: dict[str, dict[str, str]] = {}
    for run in runs:
        for lever, (digest, text) in profile.kind_contract(run.candidate_kind).level_texts(run).items():
            if len(levels.get(lever, ())) > 1 and digest in levels[lever]:
                kept = text if len(text) <= LEVEL_TEXT_CHARS else f"{text[: LEVEL_TEXT_CHARS - 1]}{ELISION}"
                texts.setdefault(lever, {})[digest] = kept
    surfaces = profile.sweepables.resolution_surfaces
    facts = {
        lever: LeverFacts(
            unset_means=profile.sweepables.unset_means_of(lever),
            knob=surfaces[lever].name if lever in surfaces and surfaces[lever].open_family is None else None,
            texts=dict(sorted(texts.get(lever, {}).items())),
        )
        for lever in sorted(levels)
    }
    return {lever: held for lever, held in facts.items() if held != LeverFacts()}


def _definition(runs: Sequence[EvalRun], templates: Mapping[str, EvalTemplate]) -> str | None:
    """What the member runs' eval says it tests: its intent, which every template of every kind states, then its
    description where it has one. None where its template no longer resolves, or the runs span several."""
    ran = {run.template_id for run in runs if run.template_id}
    template = templates.get(ran.pop()) if len(ran) == 1 else None
    if template is None:
        return None
    return "\n\n".join(part for part in (template.intent.strip(), template.description.strip()) if part)


def _stratum_names(runs: Sequence[EvalRun], templates: Mapping[str, EvalTemplate]) -> dict[str, str]:
    """Each stratum's display name as the member runs' templates declare it, by the stratum id.

    A template that no longer resolves names nothing, and a stratum no template names is absent, printed as its id. A
    stratum two templates name differently is absent too, and a name two strata would take from different templates is
    kept by neither, so a page never prints two strata alike; the warning log names each.
    """
    given: dict[str, dict[str, str]] = {}
    for template_id in sorted({run.template_id for run in runs if run.template_id}):
        template = templates.get(template_id)
        if template is None:
            continue
        for stratum, name in template.stratum_names.items():
            given.setdefault(stratum, {})[template_id] = name
    names: dict[str, str] = {}
    for stratum, by_template in given.items():
        if len(set(by_template.values())) == 1:
            names[stratum] = next(iter(by_template.values()))
        else:
            log.warning(
                "eval.stratum_names_differ stratum=%r names=%s: printed as its id until its templates name it alike",
                stratum,
                ", ".join(f"{template_id}={name!r}" for template_id, name in sorted(by_template.items())),
            )
    held = list(names.values())
    clashing = {name for name in held if held.count(name) > 1}
    if clashing:
        log.warning(
            "eval.stratum_names_clash names=%s: strata of different templates share a name, printed as their ids",
            ", ".join(sorted(map(repr, clashing))),
        )
    return {stratum: name for stratum, name in names.items() if name not in clashing}


def _declared_words(declaration: MeasureDeclaration) -> str:
    """A measure's declaration in words, for the sentence naming a difference in one."""
    direction = {True: "higher is better", False: "lower is better", None: "no better end"}[
        declaration.higher_is_better
    ]
    parts = [direction, "a guardrail" if declaration.guardrail else f"merit axis {declaration.merit_axis or 'none'}"]
    margin = declaration.materiality_threshold
    parts.append("no margin" if margin is None else f"margin {format_number(margin)}")
    bounds = declaration.value_range
    parts.append("no range" if bounds is None else f"range {format_number(bounds[0])} to {format_number(bounds[1])}")
    return ", ".join(parts)


def _as_launched(runs: Sequence[EvalRun], profile: HostProfile) -> tuple[HostProfile, list[str]]:
    """The reading host's profile with each of its measures read as the member runs were launched to read it.

    A host's declarations — and on the quick path ``grader(..., margin=, range=, guard=)`` — can differ between
    the process that launched a campaign and one that reads it later. Each run freezes how its launching host
    declared every measure to be read (``EvalRun.declared_measures``), and a measure every run that recorded a
    declaration declared alike is read on that declaration, whatever the reading host says; a difference from the
    reader's is named. Runs launched under different declarations of one measure have no one declaration to read:
    the measure keeps the reader's, with no margin read on it (no comparison on it can read ``equivalent``), and
    that is named too. Runs that recorded none (runs their host assembled without a launch) are read on the reader's.

    :param runs: The resolved member runs.
    :param profile: The reading host's profile.
    :return: ``(profile, sentences)``: the profile every lens reads, and one sentence per measure read otherwise than
        the reader declares it.
    """
    recorded = [run for run in runs if run.declared_measures]
    if not recorded:
        return profile, []
    sentences: list[str] = []
    read: dict[str, MetricDescriptor] = {}
    for name in sorted({name for run in recorded for name in run.declared_measures}):
        reader = profile.measures.get(name)
        declarations = [run.declared_measures.get(name) for run in recorded]
        if reader is None:
            sentences.append(
                f"{name} was declared by the host that launched these runs, and the reading host declares no such "
                "measure, so its readings are read as an undeclared measure's."
            )
            continue
        agreed = declarations[0]
        if agreed is None or any(declaration != agreed for declaration in declarations):
            read[name] = MetricDescriptor.model_validate({**reader.model_dump(), "materiality_threshold": None})
            sentences.append(
                f"The member runs were launched under different declarations of {name}, so it is read as the reading "
                "host declares it, with no margin: no comparison on it can read equivalent."
            )
            continue
        if declaration_of(reader) == agreed:
            continue
        read[name] = MetricDescriptor.model_validate({**reader.model_dump(), **agreed.model_dump()})
        sentences.append(
            f"{name} is read as its runs were launched to read it ({_declared_words(agreed)}), not as the reading "
            f"host now declares it ({_declared_words(declaration_of(reader))})."
        )
    if not read:
        return profile, sentences
    measures = MeasureRegistry(
        [read.get(name) or descriptor for name in profile.measures.names if (descriptor := profile.measures.get(name))],
        families=profile.measures.families,
    )
    return replace(profile, measures=measures), sentences


def _run_margins(runs: Sequence[EvalRun]) -> tuple[dict[str, float], str | None]:
    """The margins every member run declared alike on a core rate measure, and why any other was withheld.

    A margin decides what `equivalent` means for a pair of arms, so it is read only when every run of the
    campaign declared the same one on the measure — then whichever two arms a contrast sets side by side chose
    it alike. A margin some runs declared and others did not, or that runs declared differently, is read on
    none, and one sentence says so, naming the measures.

    :param runs: The resolved member runs.
    :return: ``(margins, withheld)``: the agreed margins by measure, in name order, and the sentence naming the
        measures whose declared margins disagree, or None.
    """
    declared = sorted({name for run in runs for name in run.declared_margins})
    agreed: dict[str, float] = {}
    disagreed: list[str] = []
    for name in declared:
        margins = {run.declared_margins.get(name) for run in runs}
        if len(margins) == 1 and None not in margins:
            agreed[name] = margins.pop()  # type: ignore[assignment]  # the one value, and it is not None
        else:
            disagreed.append(name)
    if not disagreed:
        return agreed, None
    return agreed, (
        f"The member runs do not all declare one margin on {', '.join(disagreed)}, so no margin is read on "
        f"{'it' if len(disagreed) == 1 else 'them'}: no comparison on {'it' if len(disagreed) == 1 else 'them'} "
        "can read equivalent. Relaunch every arm with the same margin to read one."
    )


__all__ = [
    "assemble_aspects",
    "assemble_context_bundle",
    "CampaignReadStore",
    "MeasureCollection",
    "MeasureSummary",
]
