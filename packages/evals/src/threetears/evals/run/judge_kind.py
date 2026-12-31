"""The judge kind: a judge configuration evaluated as a campaign's subject, over outputs frozen from stored results (#628).

What a judge case is, what a trial records and the kind's contract are declared in the kernel
(:mod:`threetears.evals.kernel.judge_cases`). This module is the run side of it:

- :class:`JudgeKind` — the :class:`~threetears.evals.kernel.candidate_kind.CandidateKind`. One instance is one
  judge: a model (the run's candidate model), the prompt per criterion (versioned
  :class:`~threetears.evals.schema.models.JudgeConfig` records, or the built-in prompt) and, optionally, a
  temperature every call is requested at. A trial rebuilds the judge context the case froze and sends the
  criterion's call through the engine's own :class:`~threetears.evals.run.JudgeService` — the request builders,
  :func:`~threetears.evals.run.run_judge_llm`'s parse and retry, the cost record — so the judge under test is asked
  exactly as a run's judge is asked, and nothing but the judge is called. Its grade is code: the trial lands parse
  validity and agreement with the case's labels on ``host_measures``, and the whole answer on ``kind_payload``,
  where :func:`~threetears.evals.analysis.judge_kind_readings` pools trials per judge and criterion.
- :func:`freeze_judge_cases` — freezes (output, criterion, labels) cases from a host's stored judged results into a
  judge template, and mints a case set over them. What each case freezes is what the result's judge read, rebuilt
  under the one check a re-judge and a second judge rebuild it under
  (:func:`~threetears.evals.run.rejudge.reproducible_judge_inputs`). With ``from_labels=True`` it freezes from the
  durable labels alone, reading no result: each label carries what its rater read, so a judge is calibrated on
  people's labels after a core baseline reset has deleted every run they were given on. With ``authored=`` it also
  freezes hand-written cases (:class:`~threetears.evals.kernel.AuthoredJudgeCase`) — the hard negatives no run
  stored — each labelled by its expected verdict.
- :func:`judge_case_labels` — the labels a frozen case carries: the person ratings keyed to the result, and those
  keyed to what was read (output-bound labels, #628), so a label follows a byte-identical output into its case.
- :func:`launchable_judge_kind` — the kind's launch-registry entry, for a host that launches judge campaigns
  through :func:`~threetears.evals.run.start_run`.

**Spend.** Every call a trial makes is recorded on the trial's result as a ``judge``-role usage row and nothing
else, so a judge campaign's metered spend has no ``candidate`` role at all. It is in-run spend — the run's cost
cap counts it as it counts any cell's — and is deliberately NOT written to the out-of-run ledger the way a judge
repeat's or a second judge's is: those calls score a finished run from outside it, and these are the run.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from pydantic import ValidationError

from threetears.evals.kernel.candidate_kind import (
    CandidateOutput,
    CandidatePreparationFailed,
    CandidateTelemetry,
    CellSink,
    CellSpanWindow,
    VariantConfig,
)
from threetears.evals.kernel.capped_completion import (
    call_ceiling,
    ceiling_is_estimate,
    refresh_prices,
    unpriced_because,
)
from threetears.evals.kernel.errors import NotFoundError, StorageError, ValidationFailedError
from threetears.evals.kernel.host.apparatus import ApparatusError
from threetears.evals.kernel.failed_call import failed_call_output
from threetears.evals.kernel.run_pages import iter_keyed_results
from threetears.evals.kernel.judge_cases import (
    JUDGE_CASE_KEY,
    JUDGE_KIND,
    JUDGE_KIND_ROLE,
    JUDGE_LABEL_AGREEMENT_MEASURE,
    JUDGE_PARSE_VALID_MEASURE,
    AuthoredJudgeCase,
    AuthoredVerdict,
    JudgeCase,
    JudgeCaseLabel,
    JudgeCaseSource,
    JudgeKindOverlays,
    JudgeTrial,
    JudgeTrialOutcome,
    judge_case_of,
    judge_case_payload,
)
from threetears.evals.kernel.usage_capture import CallUsage, RoleUsageLedger
from threetears.evals.run.case_sets import mint_case_set
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.run.judge import JUDGE_CALL_ATTEMPTS, JUDGE_MAX_TOKENS, defect_usage, sent_temperature
from threetears.evals.schema.completion import CompletionProtocolDefect, sent_settings_of
from threetears.evals.run.judge_service import JudgeContext, JudgeRequest, JudgeService
from threetears.evals.run.launch import (
    TEMPLATE_FIELDS,
    ArmPlan,
    CallCeiling,
    KindWiring,
    LaunchableKind,
    UnknownSubject,
    UnpricedCall,
    launch_run,
    require_candidate_model,
)
from threetears.evals.run.rejudge import reproducible_judge_inputs
from threetears.evals.run.runner import JudgeCallUnserved
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.models import (
    OUTCOME_DIM_ID,
    TRANSCRIPT_DIM_ID,
    CaseSet,
    CaseSetRef,
    EvalTestCase,
    JudgedArtifact,
    LabelKey,
    label_key_of,
    utc_now_iso,
)
from threetears.evals.schema.subject import SubjectSnapshot
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.kernel.remedies import FIND_JUDGE_CONFIG, FIND_RESULT, FIND_RUN

if TYPE_CHECKING:
    from threetears.evals.kernel.cassettes import CellCassettes
    from threetears.evals.kernel.host.eval_host import CompletionClients
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.run.judge_service import JudgeOutcome
    from threetears.evals.run.launch import LaunchHost, LaunchRequest
    from threetears.evals.schema.completion import ProviderFailureDescriber
    from threetears.evals.schema.models import CalibrationRating, EvalResult, EvalRun, EvalTemplate, JudgeConfig

log = get_logger(__name__)

#: What a launch's ``config_ids`` gives a criterion in place of a judge config's id for the engine's built-in prompt to
#: ask it. A run never records it: a criterion absent from a run's overlays was asked with the built-in prompt.
_BUILTIN: Final = "builtin"

__all__ = [
    "FrozenJudgeCase",
    "author_judge_case",
    "JudgeCaseFreezeReport",
    "JudgeCaseSkip",
    "JudgeKind",
    "PreparedJudge",
    "freeze_judge_cases",
    "judge_case_labels",
    "judge_kind",
    "launchable_judge_kind",
]

#: The namespace a frozen judge case's id is derived in, so freezing the same output, criterion and labels into
#: the same template twice names one case rather than minting a second.
_CASE_ID_NAMESPACE = uuid.UUID("4557ddbf-f5d3-4ed0-9459-1b883d5f1f70")


# =============================================================================
# Labels — the seam output-bound labels plug into
# =============================================================================


def judge_case_labels(
    storage: EvalStorage,
    scope_id: str,
    result: EvalResult,
    dim: str,
    *,
    scale: str,
    label_key: LabelKey | None = None,
) -> list[CalibrationRating]:
    """The person ratings a judge case frozen from ``result`` on ``dim`` carries as its labels.

    **Found two ways (#628).** A label is found by the RESULT it was written on — the person ratings keyed to
    ``result.id`` on ``dim`` — and, given ``label_key``, by WHAT WAS READ: every rating whose output and criterion
    fingerprints are the key's (:func:`~threetears.evals.schema.label_key_of` of the evidence the judge read and the
    criterion), so a label given on any result whose judged output is byte-identical, on the same criterion, follows
    the output into its case. Nothing else in the freeze reads ratings.

    **No label counts twice.** A rating found by both routes is one label (by its id). And a case is one output on
    one criterion, so one rater's ratings of it from two results are that rater's two opinions of the same thing:
    the later one stands, as a rater's later rating replaces the earlier one of the same result.

    Only a person's rating is a label: an agent's is another model's opinion, as agreement with people reads it
    (:func:`~threetears.evals.analysis.judge_agreement`). A rating on another scale than the criterion is asked on
    is left out, since it answers a different question.

    :param storage: The store the ratings live in.
    :param scope_id: The scope the result lives in.
    :param result: The judged result the case replays.
    :param dim: The criterion.
    :param scale: The scale the case asks the criterion on.
    :param label_key: The key of the output the case replays read on the criterion; ``None`` finds labels by the
        result alone.
    :return: The labels, oldest first, at most one per rater.
    """
    found = storage.query_calibration_ratings(scope_id, result_id=result.id)
    if label_key is not None:
        found += storage.query_calibration_ratings(scope_id, label_key=label_key)
    by_rater: dict[str, CalibrationRating] = {}
    for rating in sorted({rating.id: rating for rating in found}.values(), key=lambda r: (r.rated_at, r.id)):
        if rating.rubric_dim == dim and rating.rater_kind == "person" and rating.scale == scale:
            by_rater[rating.rater] = rating
    return sorted(by_rater.values(), key=lambda r: (r.rated_at, r.id))


# =============================================================================
# Freezing cases from stored results
# =============================================================================


class FrozenJudgeCase(EvalBaseModel):
    """One case a freeze produced: the test case, the output and criterion it replays, and how many labels it has."""

    test_case_id: str
    source_run_id: str | None
    """The run whose result the case replays; ``None`` for an authored case, which no run produced."""
    source_result_id: str | None
    """The result the case replays; ``None`` for an authored case, which replays none."""
    dim: str
    labels: int
    created: bool = False
    """Whether this freeze wrote the case; ``False`` when an identical case was already stored."""
    authored_by: str | None = None
    """The author of an authored case, whose one label is its expected verdict; ``None`` for a frozen one."""
    collected_by: str | None = None
    """The caller this freeze recorded as relaying an authored case (attested by the host for its author); ``None``
    when it relayed none (a seeded case, a host's own freeze), or when the case was already stored, whose stored relay
    stands (``judge_cases_list`` shows it)."""


class JudgeCaseSkip(EvalBaseModel):
    """A stored result, or a label, the freeze could not make a case of, and why."""

    result_id: str
    """The result skipped; for a skipped label, the result it was given on (provenance, which may be gone)."""
    reason: str
    rating_id: str | None = None
    """The label skipped by a freeze from labels; ``None`` when a result was skipped."""


class JudgeCaseFreezeReport(EvalBaseModel):
    """What a freeze froze, the case set listing it, and what it could not freeze."""

    template_id: str
    """The judge template the cases are cases of: the revision the freeze wrote, where it wrote one."""
    cases: list[FrozenJudgeCase]
    case_set: CaseSetRef | None = None
    """The case set version listing exactly these cases, in order; ``None`` when no set was asked for."""
    skipped: list[JudgeCaseSkip] = []
    revision: int | None = None
    """The template revision this freeze wrote, because it added a case to a template that already held cases
    (``revise``); ``None`` for a freeze that wrote none: the cases are of the template named."""
    superseded_template_id: str | None = None
    """The revision ``revision`` supersedes, archived and readable by id, with every run measured against it;
    ``None`` with ``revision``."""
    carried: dict[str, str] = {}
    """Each case of the superseded revision -> the id of its copy on the new one (``EvalTestCase.carried_from`` names
    the source); empty with no ``revision``."""
    stranded_case_sets: list[str] = []
    """Each case set whose newest version lists cases of the superseded revision, by its label: it still points
    there until its next version is minted over ``carried``'s copies."""


def _judge_template(template: EvalTemplate) -> EvalTemplate:
    """The template, refused unless it is of the judge kind — the only kind that reads a judge case."""
    if template.candidate_kind != JUDGE_KIND:
        raise ValidationFailedError(
            f"template {template.id!r} is of kind {template.candidate_kind!r}, not {JUDGE_KIND!r}; a judge case is "
            f"frozen into a template of the {JUDGE_KIND!r} kind, whose launch is what runs it",
            remedy="write one with judge_template_create",
        )
    return template


def _cases_of_result(
    storage: EvalStorage,
    template: EvalTemplate,
    run: EvalRun,
    result: EvalResult,
    scope_id: str,
    dims: Collection[str] | None,
) -> list[tuple[str, JudgeCase]]:
    """Every case one stored result freezes into: one per judged dim, refusing what its run cannot reproduce.

    :raises ValidationFailedError: The result's judge input cannot be rebuilt from what its run recorded.
    :raises NotFoundError: A record the run names does not load.
    """
    # The configs are the arm's, not the source's, so none needs to load; everything the judge READ must.
    inputs = reproducible_judge_inputs(storage, result, run, scope_id, request_settings="as_recorded", config_dims=())
    criteria = {dim.name: dim for dim in inputs.template.rubric}
    frozen: list[tuple[str, JudgeCase]] = []
    for dim in inputs.dims:
        if dims is not None and dim not in dims:
            continue
        criterion = criteria.get(dim)
        if criterion is None and dim not in (TRANSCRIPT_DIM_ID, OUTCOME_DIM_ID):
            continue  # recorded_judged_dims names only rubric dims and the axes; unreachable, but never guessed at
        scale = criterion.scale if criterion is not None else "ordinal"
        first = result.judge_score(dim)
        labels = judge_case_labels(
            storage,
            scope_id,
            result,
            dim,
            scale=scale,
            label_key=label_key_of(inputs.judge_evidence, criterion if criterion is not None else dim),
        )
        case = JudgeCase(
            dim=dim,
            scale=scale,
            criterion=criterion,
            intent=inputs.template.intent,
            variation=dict(inputs.test_case.variation_params),
            goal_outcomes=list(result.goal_state_outcomes),
            judged_artifact=inputs.judged_artifact,
            evidence=inputs.judge_evidence,
            labels=[
                JudgeCaseLabel(rater=rating.rater, score=rating.score, reason=rating.reason, rating_id=rating.id)
                for rating in labels
            ],
            source=JudgeCaseSource(
                run_id=run.id,
                result_id=result.id,
                test_case_id=result.test_case_id,
                first_score=first.score if first is not None else None,
                first_served_model=first.served_model if first is not None else None,
                first_judge_config_id=result.judge_config_ids.get(dim),
                first_judge_temperature=first.judge_temperature if first is not None else None,
                first_judge_sent_settings=first.judge_sent_settings if first is not None else None,
            ),
        )
        frozen.append((dim, case))
    return frozen


#: What an authored case's id is derived under in place of a source result's id, which it has none of. Not an id:
#: a result's id is a uuid, so no result's derivation can collide with it.
_AUTHORED_SOURCE = "authored"


def _carried_copies(storage: EvalStorage, template: EvalTemplate, scope_id: str) -> dict[tuple[str, str, str], str]:
    """Every case a definition reset carried into ``template`` (``EvalTestCase.carried_from``), by the identity a
    freeze derives a case's id from: its source (a result's id, or :data:`_AUTHORED_SOURCE`), its dim and its content.

    A copy keeps its source's content but not its id, so the derived id alone would not find it, and a freeze of the
    same labels or results into the new revision would store the case a second time beside it.

    :raises ValueError: A carried case holds a judge case this build cannot read.
    """
    copies: dict[tuple[str, str, str], str] = {}
    for stored in storage.query_test_cases(scope_id, template_id=template.id):
        if stored.carried_from is None or (case := judge_case_of(stored)) is None:
            continue
        source = _AUTHORED_SOURCE if case.source.result_id is None else case.source.result_id
        copies.setdefault((source, case.dim, stored.content_hash or case.content_digest()), stored.id)
    return copies


def _case_id(
    template: EvalTemplate,
    source_result_id: str | None,
    dim: str,
    digest: str,
    copies: Mapping[tuple[str, str, str], str] | None,
) -> str:
    """The id a frozen case is stored under in ``template``: derived from the template, its source, its dim and its
    content, or the id of the copy a new revision carries under that identity (``copies``)."""
    source = _AUTHORED_SOURCE if source_result_id is None else source_result_id
    if copies is not None and (copied := copies.get((source, dim, digest))) is not None:
        return copied
    return str(uuid.uuid5(_CASE_ID_NAMESPACE, f"{template.id}|{source}|{dim}|{digest}"))


@dataclass(frozen=True)
class _Revised:
    """A judge template's next revision, as :func:`_next_revision` wrote it."""

    template: EvalTemplate
    superseded: EvalTemplate
    carried: dict[str, str]
    stranded: list[str]


def _refuse_superseded(storage: EvalStorage, template: EvalTemplate, scope_id: str) -> list[EvalTemplate]:
    """Every record under the template's name, refusing a write into a revision a later one supersedes: its cases are
    the cases its runs measured, and the later revision is where the template's cases now live."""
    records = [t for t in storage.query_templates(scope_id, archived=None) if t.name == template.name]
    # A later revision that is archived supersedes nothing: it is one a failed write left incomplete, or one an
    # operator retired, and the name does not resolve to it.
    newest = max((t for t in records if not t.archived), key=lambda t: t.revision, default=template)
    if newest.revision > template.revision:
        raise ValidationFailedError(
            f"template {template.id!r} is revision {template.revision} of {template.name!r}, superseded by revision "
            f"{newest.revision} ({newest.id}); its cases are the ones its runs measured, and no case joins them",
            remedy=f"write the case into the template's newest revision ({newest.id})",
        )
    return records


def _next_revision(
    storage: EvalStorage, template: EvalTemplate, records: Sequence[EvalTemplate], scope_id: str, *, keep: str | None
) -> _Revised:
    """Write a judge template's next revision as a definition reset writes one, carrying every case of the revision
    it supersedes: a new record under the same name, the older one archived and kept for every run and case measured
    against it. Each case is copied with its content, payload, labels, stratum, name, seed record and curation state
    unchanged, the copy naming its source (``EvalTestCase.carried_from``), so the new revision is the old one's
    battery until the caller adds to it. ``keep`` names the case set the caller mints next, which is never stranded.

    :raises StorageError: A case could not be carried: the new revision is left archived and incomplete, the one it
        was to supersede stays live and unchanged, and the same write again starts a new revision.
    """
    now = utc_now_iso()
    revision = max((t.revision for t in records), default=template.revision) + 1
    written = template.model_copy(
        update={"id": str(uuid.uuid7()), "revision": revision, "archived": False, "created_at": now, "updated_at": now}
    )
    # Written archived, and made the live revision only once it holds every case: until then the name resolves to the
    # revision it supersedes, so a write that fails part-way leaves no launch a partial battery.
    storage.save_template(written.model_copy(update={"archived": True}))
    held = storage.query_test_cases(scope_id, template_id=template.id)
    carried: dict[str, str] = {}
    for done, source in enumerate(held):
        copied = source.model_copy(
            update={"id": str(uuid.uuid7()), "template_id": written.id, "carried_from": source.id, "created_at": now}
        )
        try:
            storage.save_test_case(copied)
        except StorageError as failed:
            raise StorageError(
                f"{failed.message}; {template.name!r} revision {revision} ({written.id}) was left archived with "
                f"{done} of {len(held)} case(s) carried, and revision {template.revision} ({template.id}) is still "
                "the live one, unchanged: nothing was added, and the same write again starts a new revision"
            ) from failed
        carried[source.id] = copied.id
    storage.save_template(written)
    for record in records:
        if not record.archived:
            storage.save_template(record.model_copy(update={"archived": True, "updated_at": now}))
    latest: dict[str, CaseSet] = {}
    for case_set in storage.query_case_sets(scope_id):
        if case_set.name not in latest or case_set.version > latest[case_set.name].version:
            latest[case_set.name] = case_set
    stranded = sorted(
        case_set.ref.label
        for case_set in latest.values()
        if case_set.template_id == template.id and case_set.name != keep
    )
    log.info(
        "eval.judge_template_revised name=%s revision=%d template=%s superseded=%s carried=%d stranded=%d",
        template.name,
        revision,
        written.id,
        template.id,
        len(carried),
        len(stranded),
    )
    return _Revised(template=written, superseded=template, carried=carried, stranded=stranded)


def _store_case(
    storage: EvalStorage,
    template: EvalTemplate,
    scope_id: str,
    source_result_id: str | None,
    dim: str,
    case: JudgeCase,
    seen: set[str],
    *,
    seed_name: str | None = None,
    copies: Mapping[tuple[str, str, str], str] | None = None,
) -> FrozenJudgeCase | None:
    """Write one frozen case as a test case of ``template`` unless it is stored already; ``None`` for a repeat.

    The id is derived from the template, the source result (an authored case: :data:`_AUTHORED_SOURCE`), the dim
    and the case's content, so freezing or authoring the same thing twice names the stored case. A case a reset
    carried into the template under that same identity (``copies``, :func:`_carried_copies`) is the stored case too.
    ``seed_name`` is the corpus name a seeded case is written with; a case already stored is never rewritten to carry
    one.
    """
    digest = case.content_digest()
    case_id = _case_id(template, source_result_id, dim, digest, copies)
    if case_id in seen:
        return None
    seen.add(case_id)
    stored = storage.load_test_case(case_id, scope_id)
    if stored is None:
        storage.save_test_case(
            EvalTestCase(
                id=case_id,
                scope_id=scope_id,
                template_id=template.id,
                host_payload=judge_case_payload(case),
                # The criterion is what a judge campaign's readings split by, so every measure of a cell is
                # summarised per criterion beside the pooled figure.
                stratum=dim,
                content_hash=digest,
                seed_name=seed_name,
                judged_per_unit=case.per_unit,
            )
        )
    return FrozenJudgeCase(
        test_case_id=case_id,
        source_run_id=case.source.run_id,
        source_result_id=source_result_id,
        dim=dim,
        labels=len(case.labels),
        created=stored is None,
        authored_by=case.source.authored.author if case.source.authored is not None else None,
        collected_by=case.source.authored.collected_by if case.source.authored is not None and stored is None else None,
    )


def _cases_of_labels(
    storage: EvalStorage, scope_id: str, dims: Collection[str] | None
) -> tuple[list[tuple[str, JudgeCase]], list[JudgeCaseSkip]]:
    """One case per label key the scope's person labels carry content for, and every label that carries none.

    The person ratings of the scope (on ``dims``) are grouped by their label key — an output on a criterion —
    and each group is one case: its content the oldest rated content in the group (every rating on one key read
    byte-identical evidence on one criterion, which the key proves), its labels every person rating on the key,
    one per rater, the later standing, as :func:`judge_case_labels` reads them. A group in which no rating carries
    content, and a rating with no label key, cannot be frozen, and each such rating is skipped by name with the
    reason its rating states.

    :return: ``(source result id, case)`` per case, and the skipped labels.
    """
    skipped: list[JudgeCaseSkip] = []
    by_key: dict[LabelKey, list[CalibrationRating]] = {}
    for rating in storage.query_calibration_ratings(scope_id):
        if rating.rater_kind != "person" or (dims is not None and rating.rubric_dim not in dims):
            continue
        key = rating.label_key
        if key is None:
            skipped.append(_label_skip(rating, "it carries no label key, so no output and criterion to freeze"))
            continue
        by_key.setdefault(key, []).append(rating)
    frozen: list[tuple[str, JudgeCase]] = []
    for group in by_key.values():
        ordered = sorted(group, key=lambda r: (r.rated_at, r.id))
        carrier = next((rating for rating in ordered if rating.rated is not None), None)
        if carrier is None or carrier.rated is None:
            skipped.extend(_label_skip(rating, "it carries no rated content") for rating in ordered)
            continue
        by_rater = {rating.rater: rating for rating in ordered if rating.scale == carrier.scale}
        labels = sorted(by_rater.values(), key=lambda r: (r.rated_at, r.id))
        case = JudgeCase.from_rated(
            carrier.rated,
            labels=[
                JudgeCaseLabel(rater=rating.rater, score=rating.score, reason=rating.reason, rating_id=rating.id)
                for rating in labels
            ],
            source=JudgeCaseSource(run_id=carrier.run_id, result_id=carrier.result_id),
        )
        frozen.append((carrier.result_id, case))
    return frozen, skipped


def _label_skip(rating: CalibrationRating, why: str) -> JudgeCaseSkip:
    """A label the freeze from labels could not make a case of, named, with its own stated reason beside ``why``."""
    stated = f": {rating.rated_withheld}" if rating.rated_withheld is not None else ""
    return JudgeCaseSkip(
        result_id=rating.result_id,
        rating_id=rating.id,
        reason=f"label {rating.id!r} by {rating.rater!r} on {rating.rubric_dim!r}: {why}{stated}",
    )


def author_judge_case(
    criterion_template: EvalTemplate,
    criterion: str,
    *,
    output: str,
    case_material: str,
    expected: AuthoredVerdict,
    note: str,
    author: str,
    collected_by: str | None = None,
    scenario: str | None = None,
    subject: str | None = None,
    judged_artifact: JudgedArtifact = JudgedArtifact.DOCUMENT,
) -> AuthoredJudgeCase:
    """One hand-written judge case, its criterion read from the template that words it: the one door every authored
    case passes, ``judge_case_author`` and the definition seed's ``judge_cases`` alike.

    It checks nothing about ``author``: the caller names them. ``judge_case_author`` names the person the host
    attests (``EvalHost.attests_person``) and the caller that relayed the case; the definition seed and a host's own
    code are trusted to name their authors, as a host may record a person's rating with ``rate_result``, and relay
    nothing (``collected_by`` None).

    :param criterion_template: The subject template whose rubric words the criterion.
    :param criterion: The rubric dimension's name on it.
    :param output: The output under review.
    :param case_material: What the output is judged against.
    :param expected: The verdict it must get, on the dimension's scale.
    :param note: Why it must get that verdict.
    :param author: Who wrote it: the label's rater.
    :param collected_by: The calling identity that relayed it, which the host attested for ``author``; ``None`` for a
        case the host's own code writes. Provenance only: in no digest, so not in the case's id.
    :param scenario: The scenario the judge reads; ``None`` reads the template's intent.
    :param subject: Who or what produced the output, or ``None``.
    :param judged_artifact: A document or a transcript.
    :return: The case, validated.
    :raises ValidationFailedError: The template has no such rubric dimension, or its scale cannot hold the verdict
        (naming both), or the case is otherwise not one a judge reads.
    """
    # A unit dimension is calibrated as any dimension is: a case's output is one unit as its judge reads it
    # (``unit_judge_evidence(...).artifact``: its segments, each under its tags), read against that evidence's case material
    # and subject.
    criteria = {dim.name: dim for dim in (*criterion_template.rubric, *criterion_template.unit_rubric)}
    dim = criteria.get(criterion)
    if dim is None:
        raise ValidationFailedError(
            f"template {criterion_template.id!r} has no rubric dimension {criterion!r}; its rubric is {sorted(criteria)}",
            remedy="name a dimension of that template's rubric, as templates_list shows it",
        )
    try:
        return AuthoredJudgeCase(
            criterion=dim,
            output=output,
            case_material=case_material,
            intent=scenario if scenario is not None else criterion_template.intent,
            expected=expected,
            author=author,
            note=note,
            collected_by=collected_by,
            subject=subject,
            judged_artifact=judged_artifact,
            per_unit=any(dim.name == criterion for dim in criterion_template.unit_rubric),
        )
    except ValidationError as refused:
        raise ValidationFailedError(
            "; ".join(str(error["msg"]).removeprefix("Value error, ") for error in refused.errors()),
            remedy="give a verdict the dimension's scale holds: 'pass' or 'fail' on pass/fail, 1 to 5 on ordinal",
        ) from refused


def freeze_seeded_judge_case(
    storage: EvalStorage,
    *,
    template: EvalTemplate,
    scope_id: str,
    authored: AuthoredJudgeCase,
    seed_name: str | None,
    held: Mapping[str, str],
) -> FrozenJudgeCase:
    """Freeze one seed corpus judge case into its judge template as :func:`freeze_judge_cases` freezes an authored one,
    recording the corpus name it was seeded as on the stored case (``EvalTestCase.seed_name``).

    :param storage: Where the case is written.
    :param template: The judge template, loaded.
    :param scope_id: The scope the case is stored in.
    :param authored: The case, built through ``author_judge_case``.
    :param seed_name: Its corpus name, or None for an unnamed corpus case.
    :param held: The template's stored cases, as its caller read them once: each one's ``content_hash`` -> its id. The
        copy a revision carried into this one lives under an id no case derives, so it is found here or stored twice.
    :return: The case: created, or already stored, as itself or as the copy a revision carried into this one (then left
        as it is).
    :raises ValidationFailedError: The template is not of the judge kind.
    :raises StorageError: The case could not be persisted.
    """
    _judge_template(template)
    case = JudgeCase.from_authored(authored)
    digest = case.content_digest()
    copies = {(_AUTHORED_SOURCE, case.dim, digest): held[digest]} if digest in held else {}
    frozen = _store_case(storage, template, scope_id, None, case.dim, case, set(), seed_name=seed_name, copies=copies)
    assert frozen is not None, "a first freeze is never a repeat"
    return frozen


def freeze_judge_cases(
    storage: EvalStorage,
    *,
    template: EvalTemplate,
    run_ids: Sequence[str] = (),
    scope_id: str,
    dims: Collection[str] | None = None,
    result_ids: Collection[str] | None = None,
    case_set: str | None = None,
    from_labels: bool = False,
    authored: Sequence[AuthoredJudgeCase] = (),
    revise: bool = False,
) -> JudgeCaseFreezeReport:
    """Freeze (output, criterion, labels) cases from stored judged results, or written by hand, into a judge template.

    One case per judged dim of each result: the evidence the result's judge read, rebuilt from what its run
    recorded (:func:`~threetears.evals.run.rejudge.reproducible_judge_inputs` — a result whose template was edited
    after its run, or whose run did not record its judging, is skipped with that reason), the criterion as its
    template worded it, and the person labels :func:`judge_case_labels` finds for it. A case's id is derived from
    the template, the result, the dim and everything the case freezes, so freezing the same thing twice names the
    stored case, and a re-freeze after a label changed mints a new case beside the old one. A case a definition reset
    carried into the template (``EvalTestCase.carried_from``) is named by the same identity, so a freeze of the same
    labels into the new revision names the copy rather than storing the case beside it.

    **From labels** (``from_labels=True``, and no runs or results named): the cases are the scope's durable person
    labels, one per output and criterion (:func:`_cases_of_labels`), each frozen from the content its labels carry
    (``CalibrationRating.rated``) with no run, result or trace read, so it works after a core baseline reset has
    deleted them all. A label whose content was withheld (written before ratings carried it, or rated when its run
    could not be reproduced) is skipped by name with its stated reason.

    **Authored** (``authored``, beside runs, labels, or alone): each hand-written case — a hard negative that must
    fail its criterion, an output that looks wrong and must pass — is frozen as written
    (:meth:`~threetears.evals.kernel.JudgeCase.from_authored`), its expected verdict its one label, reading nothing
    stored. Authoring the same case twice names the stored case; one whose verdict or note changed is a new case.
    The authored cases come first in the receipt and in the case set. Their authors are taken as named: this is the
    host's own door, trusted as its seed corpus is, and an action reaches it only through ``judge_case_author``,
    which writes a case under the name the host attests (``EvalHost.attests_person``). Who relayed a case
    (``collected_by``) is not part of it, so it never moves the id.

    With ``case_set``, the freeze then mints the next version of that case set listing exactly this freeze's cases,
    in order — the set a launch targets, so cases a later freeze superseded are not run by it. A freeze whose cases
    the latest version already lists exactly is answered with that version.

    **Into a template that holds cases** (``revise=True``, as every operator's write is): a freeze that would add a
    case writes the template's next revision first, as a definition reset does, carrying every case of the revision
    it supersedes, and freezes into that. Runs of two revisions never pool
    (:func:`~threetears.evals.analysis.revisions.refuse_pooled_revisions`), so the runs measured before the write and
    those after it never share a revision whose cases differ. The receipt names the revision, the one it superseded,
    each carried case's copy, and each case set left listing the superseded revision's cases. A freeze that adds
    nothing (every case already stored) writes no revision, and neither does the first freeze into a template with no
    case. A write into a revision a later one supersedes is refused, naming the newest. Everything is read and
    checked before the revision is written, so a refused freeze writes none.

    :param storage: The store the runs, their results and ratings live in, and the cases are written to.
    :param template: The judge template the cases belong to, loaded.
    :param run_ids: The judged runs whose results to freeze; empty with ``from_labels``.
    :param scope_id: The scope the runs live in, and the cases are stored in.
    :param dims: The criteria to freeze; ``None`` for every dim each result was judged on.
    :param result_ids: The results to freeze; ``None`` for every result of the runs.
    :param case_set: The case set to mint over the frozen cases, or ``None`` for none.
    :param from_labels: Freeze from the scope's durable person labels instead of from runs.
    :param authored: Hand-written cases to freeze beside whatever else is frozen, each validated when it was built (its
        verdict on its criterion's scale).
    :param revise: Write the template's next revision where it already holds cases and this freeze adds one. False
        writes in place: for a caller that writes a revision itself (a definition reset) or one whose template no run
        has measured.
    :return: The cases, the set, every result skipped with why, and the revision written, if one was.
    :raises ValidationFailedError: The template is not of the judge kind; no run, no labels and no authored case are
        named (or, from labels, a run or a result is); ``result_ids`` names a result outside the runs;
        nothing could be frozen; or, under ``revise``, the template is a revision a later one supersedes.
    :raises NotFoundError: A run does not load.
    :raises StorageError: A case or the set could not be persisted.
    :raises ValueError: A case a definition reset carried into the template holds a judge case this build cannot read.
    """
    _judge_template(template)
    if from_labels and (run_ids or result_ids is not None):
        raise ValidationFailedError(
            "a freeze from labels reads no run or result, and this one names some",
            remedy="freeze from labels alone, or from the named runs without from_labels",
        )
    if not run_ids and not from_labels and not authored:
        raise ValidationFailedError(
            "a freeze was named no judged run, no labels and no authored case",
            remedy=(
                f"name at least one judged run whose results to freeze ({FIND_RUN}), freeze from labels, or author a "
                "case"
            ),
        )
    cases: list[FrozenJudgeCase] = []
    skipped: list[JudgeCaseSkip] = []
    seen: set[str] = set()
    copies = _carried_copies(storage, template, scope_id)
    wanted = None if result_ids is None else set(result_ids)
    found: set[str] = set()

    def frozen_cases() -> Iterator[tuple[str | None, str, JudgeCase]]:
        """Every case this freeze names, as ``(source result, dim, case)``, authored ones first: each result read a
        page at a time and let go before the next, with what could not be frozen noted in ``skipped``."""
        for written in authored:
            case = JudgeCase.from_authored(written)
            yield None, case.dim, case
        if from_labels:
            labelled, unlabelled = _cases_of_labels(storage, scope_id, dims)
            skipped.extend(unlabelled)
            for source_result_id, case in labelled:
                yield source_result_id, case.dim, case
        for run_id in run_ids:
            run = storage.load_eval_run(run_id, scope_id)
            if run is None:
                raise NotFoundError("run", run_id, remedy=FIND_RUN)
            # The run's keys, then its results by id a page at a time (the named ones alone when results are named),
            # each frozen and let go before the next page is read.
            keys = storage.query_eval_result_keys_by_run(run.id, scope_id)
            for result in iter_keyed_results(
                storage, scope_id, [key for key in keys if wanted is None or key.id in wanted]
            ):
                found.add(result.id)
                try:
                    frozen = _cases_of_result(storage, template, run, result, scope_id, dims)
                except (ValidationFailedError, NotFoundError) as refused:
                    skipped.append(JudgeCaseSkip(result_id=result.id, reason=str(refused)))
                    continue
                if not frozen:
                    skipped.append(
                        JudgeCaseSkip(result_id=result.id, reason="none of the dims asked for was judged on it")
                    )
                for dim, case in frozen:
                    yield result.id, dim, case

    def refuse_stray() -> None:
        if wanted is not None and (stray := sorted(wanted - found)):
            raise ValidationFailedError(
                f"result(s) {stray} are not results of the named runs in this scope",
                remedy=f"name results of those runs ({FIND_RESULT})",
            )

    revised: _Revised | None = None
    if revise and (held := {case.id for case in storage.query_test_cases(scope_id, template_id=template.id)}):
        # Read once before anything is written: whether the freeze adds a case decides whether a revision is written
        # at all, and a freeze that will be refused must not leave one behind.
        records = _refuse_superseded(storage, template, scope_id)
        adds = False
        for source_result_id, dim, case in frozen_cases():
            adds = adds or _case_id(template, source_result_id, dim, case.content_digest(), copies) not in held
        refuse_stray()
        skipped.clear()
        found.clear()
        if adds:
            revised = _next_revision(storage, template, records, scope_id, keep=case_set)
            template = revised.template
            copies = _carried_copies(storage, template, scope_id)
    for source_result_id, dim, case in frozen_cases():
        minted_case = _store_case(storage, template, scope_id, source_result_id, dim, case, seen, copies=copies)
        if minted_case is not None:
            cases.append(minted_case)
    refuse_stray()
    if not cases:
        empty = "the scope holds no person label" if from_labels else "the runs have no results"
        why = "; ".join(f"{skip.result_id}: {skip.reason}" for skip in skipped) or empty
        raise ValidationFailedError(
            f"no judge case could be frozen — {why}",
            remedy=(
                "have a person rate judged results on this build (run.rate_result with rater_kind 'person', or "
                "result_rate_person relaying their ratings; an agent's result_rate rating is not a label), which "
                "stores what each label rated, and freeze again"
                if from_labels
                else "freeze from judged runs whose results recorded their judging, or launch the template again for "
                "one"
            ),
        )
    minted: CaseSetRef | None = None
    if case_set is not None:
        ids = [case.test_case_id for case in cases]
        versions = storage.query_case_sets(scope_id, name=case_set)
        latest = versions[0] if versions else None
        if latest is not None and latest.template_id == template.id and latest.test_case_ids == ids:
            minted = latest.ref
        else:
            minted = mint_case_set(
                storage, scope_id=scope_id, name=case_set, template_id=template.id, test_case_ids=ids
            ).ref
    log.info(
        "eval.judge_cases_freeze template=%s from_labels=%s runs=%d authored=%d cases=%d created=%d skipped=%d "
        "case_set=%s",
        template.id,
        from_labels,
        len(run_ids),
        len(authored),
        len(cases),
        sum(1 for case in cases if case.created),
        len(skipped),
        minted.label if minted is not None else "none",
    )
    return JudgeCaseFreezeReport(
        template_id=template.id,
        cases=cases,
        case_set=minted,
        skipped=skipped,
        revision=revised.template.revision if revised is not None else None,
        superseded_template_id=revised.superseded.id if revised is not None else None,
        carried=revised.carried if revised is not None else {},
        stranded_case_sets=revised.stranded if revised is not None else [],
    )


# =============================================================================
# The kind
# =============================================================================


@dataclass
class _CellClient:
    """One cell's view of the judge's client: every completion it returned, and the call that raised.

    Per cell, so what it records is this trial's. It owns nothing — the client it forwards to is the kind's, and
    is released with the kind — so releasing it is a no-op.
    """

    inner: Any
    completions: list[Any] = field(default_factory=list)
    failure: BaseException | None = None

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> Any:
        """Forward one call and keep its completion, or the exception it raised.

        :param system: The system prompt.
        :param user: The user message.
        :param response_format: The provider directive.
        :return: The provider's completion, unchanged.
        """
        try:
            completion = await self.inner.generate(system=system, user=user, response_format=response_format)
        # prawduct:ok-broad-except — not swallowed: recorded so invoke can tell a call that failed from a reply that broke the protocol, then re-raised
        except Exception as exc:
            self.failure = exc
            raise
        self.completions.append(completion)
        return completion

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        """The ceiling of one request on the client this forwards to, or ``None`` when it cannot say.

        :param system: The system prompt.
        :param user: The user message.
        :param response_format: The provider directive.
        :return: The kind's client's own ceiling for the pair.
        """
        return call_ceiling(self.inner, system=system, user=user, response_format=response_format)

    async def refresh_prices(self) -> None:
        """Bring the forwarded-to client's prices up to date, as :func:`refresh_prices` asks of it."""
        await refresh_prices(self.inner)

    async def aclose(self) -> None:
        """Release nothing: the client this forwards to is the kind's."""


@dataclass
class PreparedJudge:
    """One cell's judge: the model it binds, and the cell's tracing windows."""

    model: str
    span_window: CellSpanWindow


class JudgeKind:
    """A judge configuration as a candidate: asks each frozen case's criterion of one judge, and grades the answer by code.

    One instance is one judge — its model, its prompt per criterion and its temperature — and drives every cell of
    a run; a cell's state lives on what :meth:`prepare` returns and on the per-cell client view :meth:`invoke`
    builds. The clients it builds are its own: release them with :meth:`aclose` (or use it as an async context
    manager) once its run ends.
    """

    #: Graded by code against what the case froze: no judge phase runs over a judge kind's cells.
    judged_artifact = JudgedArtifact.UNJUDGED
    #: No limit of the kind's own: a cell's state is its :class:`PreparedJudge` and the per-cell client view
    #: :meth:`invoke` builds, and the judge clients it shares across cells are completion clients, which the
    #: port requires to be safe to call from several cells at once
    #: (:class:`~threetears.evals.schema.completion.CompletionClient`); building one on first ask awaits nothing.
    max_concurrent_cells: int | None = None

    def __init__(
        self,
        *,
        clients: CompletionClients,
        model: str,
        failure_describer: ProviderFailureDescriber,
        configs: Mapping[str, JudgeConfig] | None = None,
        temperature: float | None = None,
    ) -> None:
        """Bind the judge under test.

        :param clients: The host's client factory; every call is asked of a ``judge``-role client bound to ``model``.
        :param model: The judge's model — the run's candidate model, which every criterion is sent to.
        :param failure_describer: The host's reading of what a judge client raises — the only thing that can say a call
            was refused for the calling account.
        :param configs: criterion -> the versioned config whose prompt asks it; a criterion absent from the map is
            asked with the built-in prompt.
        :param temperature: The temperature every call is requested at; ``None`` for what each criterion's prompt asks
            for (its config's, else the default an unconfigured criterion is judged at).
        :raises ValueError: A config is keyed by another criterion than the one it asks, or names a model of its own
            other than ``model`` — the judge under test is the one named here, and a config pinning another would
            score that criterion with a judge the run does not name.
        """
        configs = dict(configs or {})
        for dim, config in configs.items():
            if config.rubric_dim_id != dim:
                raise ValueError(f"judge config {config.id!r} asks {config.rubric_dim_id!r}, not {dim!r}")
            if config.model and config.model != model:
                raise ValueError(
                    f"judge config {config.id!r} pins model {config.model!r}, and this judge is {model!r}; a judge "
                    "campaign's arm names its model once, as its candidate model"
                )
        self._clients = clients
        self._model = model
        self._failure_describer = failure_describer
        self._configs = configs
        self._temperature = temperature
        # One client per temperature the kind judges at (one or two), so a frozen map rebuilt whole.
        self._built: Mapping[float | None, Any] = MappingProxyType({})

    @property
    def model(self) -> str:
        """The judge's model."""
        return self._model

    def _client(self, temperature: float | None) -> Any:
        """The kind's judge client at ``temperature``, built on first ask and kept for every later cell."""
        sent = self._temperature if self._temperature is not None else temperature
        if sent not in self._built:
            self._built = MappingProxyType({**self._built, sent: self._clients("judge", self._model, temperature=sent)})
        return self._built[sent]

    def ceiling_is_estimate(self) -> bool:
        """Whether the judge clients this kind has built bound their calls on estimates (rates the host's pricer does
        not guarantee): asked once its cases are priced, for its largest call's
        :attr:`~threetears.evals.run.CallCeiling.estimate`.

        :return: Whether any of them does.
        """
        return any(ceiling_is_estimate(client) for client in self._built.values())

    async def aclose(self) -> None:
        """Release every client this kind built, the first failure re-raised after all were offered a release."""
        built = list(self._built.values())
        self._built = MappingProxyType({})
        first: BaseException | None = None
        for client in built:
            try:
                await client.aclose()
            except (
                Exception
            ) as exc:  # prawduct:allow prawduct/broad-except -- one client's teardown must not strand the others
                # NOSILENT: the first failure is raised once every client has been offered its release.
                contain(exc, log=log, what="releasing a judge kind's client failed; its pool may leak")
                first = first or exc
        if first is not None:
            raise first

    async def __aenter__(self) -> JudgeKind:
        """Enter a scope that releases the kind's clients on exit."""
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Release the kind's clients."""
        await self.aclose()

    async def prepare(
        self,
        *,
        subject_snapshot: Any,
        variant_config: VariantConfig,
        world_seed: Any,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: Any,
    ) -> PreparedJudge:
        """Bind this cell's windows, refusing a cell recorded against another model than this judge's.

        :param subject_snapshot: Unread — the judge under test is the one this kind holds.
        :param variant_config: This cell's contestant stack; its model is the judge's.
        :param world_seed: Unread — a judge perceives no world.
        :param span_window: This cell's tracing windows, opened in :meth:`invoke`.
        :param cassettes: Unwired — a judge calls no tool a cassette could record, so the engine refuses a cassette run.
        :param world: Unread.
        :return: The cell's bound model and windows.
        :raises CandidatePreparationFailed: The cell's model is not this judge's.
        """
        if variant_config.candidate_model != self._model:
            raise CandidatePreparationFailed(
                f"apparatus: this cell is recorded against model {variant_config.candidate_model!r} but the judge "
                f"under test is {self._model!r}, so running it would report one judge's answers under another's "
                "name — wire one judge kind per judge model",
                termination="factory_failed",
            )
        return PreparedJudge(model=self._model, span_window=span_window)

    def client_for_case(self, test_case: EvalTestCase) -> Any:
        """The client :meth:`invoke`'s call for ``test_case`` goes through, built on first ask and kept.

        What a launch brings up to date (``refresh_prices``) before it prices the case's call, and asks why when the
        call cannot be priced.

        :param test_case: The cell's case, carrying the judge case in its ``host_payload``.
        :return: The kind's judge client at the temperature the case's criterion is asked at.
        :raises ValueError: As :meth:`price_case` raises it.
        """
        case = judge_case_of(test_case)
        if case is None:
            raise ValueError(f"test case {test_case.id!r} carries no judge case to price")
        service = JudgeService(
            client_factory=lambda _model, temperature: self._client(temperature),
            configs=self._configs,
            failure_describer=self._failure_describer,
        )
        return service.client_for(self._request(service, case, _context_of(test_case, case)))

    def price_case(self, test_case: EvalTestCase) -> float | None:
        """The ceiling of the call :meth:`invoke` makes for ``test_case``, built as it builds it.

        What a launch prices an arm's largest call by before anything is spent
        (:attr:`~threetears.evals.run.LaunchableKind.price_largest_call`): a call whose ceiling is above the run's
        cap on its own is one the run could never make.

        :param test_case: The cell's case, carrying the judge case in its ``host_payload``.
        :return: The ceiling in dollars, every attempt included; ``None`` when the client cannot price the call.
        :raises ValueError: The case carries no readable judge case, or its criterion cannot be asked — the plan refuses
            every such case before this is asked (:func:`launchable_judge_kind`), so reaching one is a defect —
            or the client priced the call at an amount no ceiling can be (negative, or not finite).
        """
        case = judge_case_of(test_case)
        if case is None:
            raise ValueError(f"test case {test_case.id!r} carries no judge case to price")
        service = JudgeService(
            client_factory=lambda _model, temperature: self._client(temperature),
            configs=self._configs,
            failure_describer=self._failure_describer,
        )
        return service.price_ceiling(self._request(service, case, _context_of(test_case, case)))

    def _request(self, service: JudgeService, case: JudgeCase, context: JudgeContext) -> JudgeRequest:
        """The call the case's criterion is asked in, built by the judge service exactly as a run's judge builds it."""
        if case.dim == TRANSCRIPT_DIM_ID:
            return service.transcript_request(context)
        if case.dim == OUTCOME_DIM_ID:
            return service.outcome_request(context)
        if case.criterion is None:
            raise ValueError(_NO_CRITERION.format(dim=case.dim))
        return service.dimension_request(case.criterion, context)

    async def invoke(self, instance: PreparedJudge, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        """Ask the judge under test the case's criterion over the frozen evidence, and grade its answer.

        Raises only what fails the run outside the judge's answer: a
        :class:`~threetears.evals.run.runner.JudgeCallUnserved` carrying the rig's
        :class:`~threetears.evals.kernel.host.ApparatusError` (a replayed judge whose recording holds no call for the
        prompt, :class:`~threetears.evals.testing.RecordingRefused`), on which the runner records the cell
        ``apparatus_failed`` naming the call and fails the run with the fault, as a scoring judge's miss does, never a
        trial graded ``no_reply`` and charged to the judge; and a
        :class:`~threetears.evals.schema.completion.CompletionProtocolDefect`, which fails the run. A case that cannot
        be read is the harness's (``infra_errors``, the cell excluded). The judge's
        own call failing is the candidate's (``candidate_errors``) — unless the host's describer says the call was the
        account's, which excludes the cell and stops the run (``account_refused``), or the provider's (it declined the
        call: a rate limit, or the provider overloaded or unavailable), which excludes the cell and lets the run go
        on. A reply
        that came back is a measurement whatever it says: a score, a "can't tell", or a reply that broke the
        protocol, which is what parse validity counts.

        :param instance: What :meth:`prepare` bound.
        :param test_case: The cell's case, carrying the judge case in its ``host_payload``.
        :param sink: This cell's sink, which keeps the one call in the cell's spend: what it cost is added when it
            returns. It refuses nothing.
        :return: The answer, its code grade on ``host_measures``, the trial on ``kind_payload``, and the call's spend as
            the ``judge`` role's usage.
        """
        scopes = instance.span_window
        with scopes.identity():
            try:
                case = judge_case_of(test_case)
            except ValueError as exc:
                return CandidateOutput(infra_errors=[f"apparatus: {exc}"])
            if case is None:
                return CandidateOutput(
                    infra_errors=[
                        f"apparatus: test case {test_case.id} carries no judge case under host_payload[{JUDGE_CASE_KEY!r}]"
                    ]
                )
            cell = _CellClient(inner=None)

            def client_for(_model: str | None, temperature: float | None) -> _CellClient:
                cell.inner = self._client(temperature)
                return cell

            service = JudgeService(
                client_factory=client_for, configs=self._configs, failure_describer=self._failure_describer
            )
            try:
                request = self._request(service, case, _context_of(test_case, case))
            except ValueError as exc:
                return CandidateOutput(infra_errors=[f"apparatus: test case {test_case.id}'s judge case: {exc}"])
            await refresh_prices(service.client_for(request))
            try:
                with scopes.collecting():
                    outcome = await service.score_request(request, case_id=test_case.id)
            except ApparatusError as fault:
                # The rig could not serve the judge's call (a replay's miss): no answer of the judge's, so no trial.
                # A judge call's miss fails the run, never one excluded trial, so a replay never reads on fewer trials
                # in silence (owner ruling, #1162): carried through ``invoke`` for the runner to fail the run naming it.
                raise JudgeCallUnserved(fault) from fault
            except CompletionProtocolDefect as defect:
                # The host's completion type fails the run (raised through ``invoke``), but its billed calls are
                # added and reported as this cell's spend, so the runner records them.
                billed = defect_usage(defect)
                if billed is not None:
                    sink.add_spend("candidate", billed.cost_usd)
                    ledger = RoleUsageLedger(role=JUDGE_KIND_ROLE)
                    ledger.add_llm_result(replace(billed, model=billed.model or self._model))
                    rows = ledger.rows()
                    turns = len(cell.completions)
                    sink.report_progress(
                        lambda: CandidateOutput(telemetry=CandidateTelemetry(usage=rows, turns_delivered=turns))
                    )
                raise
            sink.add_spend("candidate", outcome.usage.cost_usd if outcome.usage is not None else 0.0)
        return self._graded(case, test_case, request, outcome, cell)

    def _graded(
        self, case: JudgeCase, test_case: EvalTestCase, request: JudgeRequest, outcome: JudgeOutcome, cell: _CellClient
    ) -> CandidateOutput:
        """The cell's output: the trial, its code grade, and its spend under the judge role."""
        ledger = RoleUsageLedger(role=JUDGE_KIND_ROLE)
        if outcome.usage is not None:
            usage: CallUsage = outcome.usage
            ledger.add_llm_result(replace(usage, model=usage.model or self._model))
        telemetry = CandidateTelemetry(usage=ledger.rows(), turns_delivered=len(cell.completions))
        last = cell.completions[-1] if cell.completions else None
        outcome_kind: JudgeTrialOutcome
        if outcome.score is not None:
            outcome_kind = "scored"
        elif outcome.cannot_tell is not None:
            outcome_kind = "cannot_tell"
        elif cell.failure is not None:
            outcome_kind = "no_reply"
        else:
            outcome_kind = "invalid"
        score = outcome.score
        # A completion carrying no temperature is the host's defect (CompletionProtocolDefect), raised through invoke
        # to fail the run as it does on every other judge path, never folded into this one trial.
        sent = score.judge_temperature if score is not None else (sent_temperature(last) if last is not None else None)
        # What the call was sent with, by the same rule: the score's record, else the last completion's report, else
        # unverified. A wrong-typed member is the host's defect, raised like a missing temperature.
        sent_settings = (
            score.judge_sent_settings if score is not None else (sent_settings_of(last) if last is not None else None)
        )
        trial = JudgeTrial(
            test_case_id=test_case.id,
            dim=case.dim,
            scale=case.scale,
            axis=request.axis,
            criterion_digest=case.criterion_digest(),
            case_digest=case.content_digest(),
            source_result_id=case.source.result_id,
            labels=case.labels,
            outcome=outcome_kind,
            score=score.score if score is not None else None,
            reasoning=score.reasoning if score is not None else None,
            cannot_tell=outcome.cannot_tell,
            error=outcome.error,
            served_model=(score.served_model if score is not None else (getattr(last, "served_model", None) or None)),
            judge_config_id=request.judge_config_id,
            judge_temperature=sent,
            judge_sent_settings=sent_settings,
        )
        payload = trial.model_dump(mode="json")
        if outcome_kind == "no_reply":
            error = outcome.error or "the judge's call failed"
            # An account's refusal or a provider's decline measured them, not the judge under test, so the trial is
            # excluded; a failure no describer placed is the judge's.
            return failed_call_output(
                outcome.owner or "candidate",
                error,
                refused="judge: the call was refused for the calling account",
                declined="judge: the provider declined the call",
                failed="judge",
                unserved="judge: the call named a model the provider does not serve",
                log=lambda what, level: log.log(level, "%s, case %s: %s", what, test_case.id, error),
                telemetry=telemetry,
                kind_payload=payload,
            )
        measures: dict[str, bool | float | str] = {JUDGE_PARSE_VALID_MEASURE: outcome_kind != "invalid"}
        if score is not None and case.labels:
            measures[JUDGE_LABEL_AGREEMENT_MEASURE] = sum(
                1 for label in case.labels if label.score == score.score
            ) / len(case.labels)
        if outcome_kind == "invalid":
            log.info("Judge kind's reply broke the protocol for case %s: %s", test_case.id, outcome.error)
        return CandidateOutput(
            output=[
                {
                    "outcome": outcome_kind,
                    "score": trial.score,
                    "reasoning": trial.reasoning,
                    "cannot_tell": trial.cannot_tell,
                    "error": trial.error,
                }
            ],
            host_measures=measures,
            telemetry=telemetry,
            kind_payload=payload,
        )


def _context_of(test_case: EvalTestCase, case: JudgeCase) -> JudgeContext:
    """What the judge reads of ``case``: the frozen evidence, under the stored case's id."""
    return JudgeContext(
        case_id=test_case.id,
        intent=case.intent,
        variation=dict(case.variation),
        goal_outcomes=list(case.goal_outcomes),
        judged_artifact=case.judged_artifact,
        judge_evidence=case.evidence,
    )


def judge_kind(
    storage: EvalStorage,
    clients: CompletionClients,
    *,
    model: str,
    scope_id: str,
    failure_describer: ProviderFailureDescriber,
    overlays: JudgeKindOverlays | None = None,
) -> JudgeKind:
    """The judge kind for one arm, its configs loaded from the store: what a launcher builds per arm.

    :param storage: The store the configs live in.
    :param clients: The host's client factory.
    :param model: The arm's judge model (its candidate model).
    :param scope_id: The scope the configs live in.
    :param failure_describer: The host's reading of what a judge client raises.
    :param overlays: The arm's overlays — its prompt per criterion and its temperature; ``None`` for the built-in
        prompt on every criterion at each prompt's own temperature. Asked exactly as given: a criterion left out is
        asked with the built-in prompt, whatever the scope's active config, since the run the caller records says so.
        A launch settles what it leaves out before this is built (:func:`launchable_judge_kind`).
    :return: The kind, owning the clients it builds.
    :raises NotFoundError: A config the overlays name does not load.
    :raises ValidationFailedError: A config asks another criterion than it is named for, or pins another model.
    """
    overlays = overlays if overlays is not None else JudgeKindOverlays()
    configs: dict[str, JudgeConfig] = {}
    for dim, config_id in overlays.config_ids.items():
        config = storage.load_judge_config(config_id, scope_id)
        if config is None:
            raise NotFoundError("judge_config", config_id, remedy=FIND_JUDGE_CONFIG)
        configs[dim] = config
    try:
        return JudgeKind(
            clients=clients,
            model=model,
            failure_describer=failure_describer,
            configs=configs,
            temperature=overlays.temperature,
        )
    except ValueError as exc:
        raise ValidationFailedError(
            str(exc),
            remedy="name each judge config under the criterion it was authored for, pinning no model but the arm's",
        ) from exc


#: Why a judge case on a dimension other than the transcript and outcome cannot be asked: it names no criterion.
_NO_CRITERION = "judge case on {dim!r} carries no criterion to ask"


def _template_cases(storage: EvalStorage, template: EvalTemplate, scope_id: str) -> list[EvalTestCase]:
    """The judge template's stored live cases, in storage order — what an arm runs when its launch names no set.

    Every live case, readable or not: one this build cannot read is refused by the plan (:func:`_refuse_unaskable`),
    naming it, rather than dropped from the arm without a word — a dropped case is a set nobody chose.
    """
    return [case for case in storage.query_test_cases(scope_id, template_id=template.id) if not case.archived]


def _unaskable(case: EvalTestCase) -> str | None:
    """Why the judge kind could not ask ``case``'s criterion — no readable judge case, or no criterion — or ``None``."""
    try:
        judge = judge_case_of(case)
    except ValueError as exc:
        return str(exc)
    if judge is None:
        return f"test case {case.id!r} carries no judge case under host_payload[{JUDGE_CASE_KEY!r}]"
    if judge.dim not in (TRANSCRIPT_DIM_ID, OUTCOME_DIM_ID) and judge.criterion is None:
        return f"test case {case.id!r}: " + _NO_CRITERION.format(dim=judge.dim)
    return None


def _refuse_unaskable(template: EvalTemplate, cases: list[EvalTestCase]) -> None:
    """Refuse an arm any of whose cases the judge kind could not ask, naming every one — before anything is spent.

    :raises ValidationFailedError: A case carries no readable judge case, or no criterion to ask.
    """
    if reasons := [reason for case in cases if (reason := _unaskable(case)) is not None]:
        raise ValidationFailedError(
            f"template {template.id!r} holds {len(reasons)} case(s) the judge kind cannot ask: " + "; ".join(reasons),
            remedy="re-freeze them with judge_cases_freeze, or launch a case set without them (case_set_mint)",
        )


def _settled_overlays(
    storage: EvalStorage, request: LaunchRequest, cases: Sequence[EvalTestCase]
) -> tuple[JudgeKindOverlays, JudgeKindOverlays, list[str]]:
    """The overlays a fresh launch's arm runs with, each criterion its cases ask given its prompt, and what to say of it.

    A criterion the launch leaves out is asked with the scope's active judge config, by id, as any judged run asks it.
    One the launch names :data:`_BUILTIN`, or the scope has no config for, is asked with the built-in prompt, which the
    settled overlays say by leaving it out, as every stored run does.

    :param storage: The store the configs live in.
    :param request: The arm.
    :param cases: The cases it runs, each carrying a readable judge case.
    :return: The settled overlays; the same as a later launch names them to ask the same prompts, whatever has become
        active since (:data:`_BUILTIN` for each criterion the built-in prompt asks); and a sentence naming the prompt
        each criterion is asked with, then one naming any config the launch gives a criterion no case asks.
    :raises ValidationFailedError: The active config of a criterion the launch leaves out pins another model than the
        arm's.
    """
    overlays = request.overlays_as(JudgeKindOverlays) if request.overlays is not None else JudgeKindOverlays()
    model = require_candidate_model(request, None)
    config_ids = {dim: config_id for dim, config_id in overlays.config_ids.items() if config_id != _BUILTIN}
    asked = sorted({judge.dim for case in cases if (judge := judge_case_of(case)) is not None})
    active: list[str] = []
    named: list[str] = []
    builtin: list[str] = []
    without: list[str] = []
    for dim in asked:
        if dim in config_ids:
            named.append(f"{dim} ({config_ids[dim]!r})")
        elif dim in overlays.config_ids:
            builtin.append(dim)
        elif (config := storage.load_active_judge_config(dim, request.scope_id)) is None:
            without.append(dim)
        elif config.model and config.model != model:
            raise ValidationFailedError(
                f"this scope's active judge config for {dim!r}, {config.id!r} ({config.name!r}), pins model "
                f"{config.model!r}, and this arm's judge is {model!r}, so the arm cannot ask {dim!r} with it",
                remedy=(
                    f"launch the arm on {config.model!r}, or name in the overlays' config_ids what asks {dim!r}: another "
                    f"judge config's id, or {_BUILTIN!r} for the engine's built-in prompt. {FIND_JUDGE_CONFIG}"
                ),
            )
        else:
            config_ids[dim] = config.id
            active.append(f"{dim} ({config.id!r}, {config.name!r})")
    said = [
        f"{prompt} {', '.join(dims)}{why}"
        for prompt, dims, why in (
            ("this scope's active judge config for", active, ""),
            ("the judge config the launch names for", named, ""),
            ("the engine's built-in prompt for", builtin, ", as the launch names"),
            ("the engine's built-in prompt for", without, ", which this scope has no active judge config for"),
        )
        if dims
    ]
    notices = [f"The judge is asked with {'; with '.join(said)}"]
    if idle := sorted(set(overlays.config_ids) - set(asked)):
        notices.append(
            f"config_ids names {', '.join(map(repr, idle))}, which no case of this launch asks, so nothing is asked "
            f"with it; the cases ask {', '.join(map(repr, asked))}"
        )
    pinned = {**overlays.config_ids, **dict.fromkeys(without, _BUILTIN), **config_ids}
    return (
        overlays.model_copy(update={"config_ids": config_ids}),
        overlays.model_copy(update={"config_ids": pinned}),
        notices,
    )


def _judge_subject(subject_id: str, _scope_id: str) -> UnknownSubject | None:
    """The judge kind's subject resolver: any non-blank label names the judge an arm measures.

    A judge arm's subject is not something the host holds — the snapshot is built from the label itself — so there
    is nothing to look up, and only a blank label, which no run could group by, is refused.

    :param subject_id: The label the launch names its judge by.
    :param _scope_id: Unused; a label is a label in every scope.
    :return: ``None`` for a non-blank label; an :class:`~threetears.evals.run.UnknownSubject` for a blank one.
    """
    if subject_id.strip():
        return None
    return UnknownSubject(remedy="name the judge being measured with a non-blank label, such as 'the matrix judge'")


def launchable_judge_kind(launch_host: Callable[[], LaunchHost]) -> LaunchableKind:
    """The judge kind's entry in a host's launch registry: each arm one judge over the template's frozen cases.

    A host launching judge campaigns through :func:`~threetears.evals.run.start_run` registers this under
    :data:`~threetears.evals.kernel.JUDGE_KIND` and declares :data:`~threetears.evals.kernel.JUDGE_KIND_CONTRACT`
    on its profile, so each arm's prompt per criterion and temperature arrive as its overlays. A criterion the overlays
    name no config for is asked with the scope's active one, as any judged run asks it, and the run records its id;
    ``"builtin"`` in place of an id asks the engine's built-in prompt. The launch and its estimate say which prompt asks
    each criterion. A run taken up again asks what it recorded. An arm's model is its candidate model. The arm runs its
    launch's case set when it names one, else every live judge case of the template. No simulator, no judge of its own
    (the judge is the candidate), no cassette, and no generated case.

    :param launch_host: Returns the launch host the entry is registered on, which the launcher hands the launch tail;
        a callable because the host is built with its registry, this entry in it.
    :return: The registry entry.
    """

    def plan(request: LaunchRequest) -> ArmPlan:
        host = launch_host().eval_host
        cases = request.cases_or(_template_cases(host.storage, request.template, request.scope_id))
        if not cases:
            raise ValidationFailedError(
                f"template {request.template.id!r} holds no judge case to run",
                remedy="freeze some with judge_cases_freeze",
            )
        _refuse_unaskable(request.template, cases)
        overlays = pinned = None
        # A run taken up again asks what it recorded, whatever the scope's active configs are now.
        if request.resuming is None:
            overlays, pinned, notices = _settled_overlays(host.storage, request, cases)
            for notice in notices:
                request.launch_group.disclose(notice)
        return ArmPlan(
            case_count=len(cases),
            candidate_model=require_candidate_model(request, None),
            judge=None,
            simulator_model=None,
            overlays=overlays,
            pinned_overlays=pinned,
        )

    def built(request: LaunchRequest) -> tuple[JudgeKind, list[EvalTestCase]]:
        host = launch_host().eval_host
        overlays = request.overlays_as(JudgeKindOverlays) if request.overlays is not None else JudgeKindOverlays()
        kind = judge_kind(
            host.storage,
            host.completion_clients("a judge campaign"),
            model=require_candidate_model(request, None),
            scope_id=request.scope_id,
            failure_describer=host.failure_describer,
            overlays=overlays,
        )
        return kind, request.cases_or(_template_cases(host.storage, request.template, request.scope_id))

    async def price_largest_call(request: LaunchRequest) -> CallCeiling | UnpricedCall | None:
        # Every case's call is priced as invoke builds it — the prompt is the case's frozen evidence, so the
        # largest call is the case with the most of it — on the clients the run's cells would call through, each
        # brought up to date first: a fresh process has read no price catalogue yet. A case whose call still cannot
        # be priced makes the largest call unknown, which a cost cap refuses.
        kind, cases = await run_blocking(launch_host().eval_host.blocking_executor, built, request)
        try:
            for client in {id(client): client for client in map(kind.client_for_case, cases)}.values():
                await refresh_prices(client)
            priced: list[tuple[float, str]] = []
            for case in cases:
                ceiling = kind.price_case(case)
                if ceiling is None:
                    return UnpricedCall(
                        call=f"the judge call on case {case.id!r} on {kind.model!r}",
                        why=unpriced_because(kind.client_for_case(case)),
                    )
                priced.append((ceiling, case.id))
            estimate = kind.ceiling_is_estimate()
        finally:
            await kind.aclose()
        if not priced:
            return None
        usd, case_id = max(priced)
        return CallCeiling(
            estimate=estimate,
            usd=usd,
            call=(
                f"the judge call on case {case_id!r} ({JUDGE_CALL_ATTEMPTS} request(s): the first and its parse "
                f"retry, each asking up to {JUDGE_MAX_TOKENS} output tokens) on {kind.model!r}"
            ),
            lowered_by=(
                "a cheaper judge model; shorter frozen evidence on the largest case (re-freeze it, or launch a case "
                "set without it); or, on the host, a judge-role client that re-sends a request fewer times (its "
                "retry policy multiplies every request's ceiling) or whose price_ceiling prices the "
                f"{JUDGE_MAX_TOKENS}-token output cap the judge asks for rather than a larger one"
            ),
        )

    async def launch(request: LaunchRequest) -> Any:
        launching = launch_host()
        host = launching.eval_host
        model = require_candidate_model(request, None)
        if request.arm_plan is None and request.resuming is None:
            # A host that launches without planning its arms (no cap is enforced) has its overlays settled here.
            request = replace(request, overlays=(await run_blocking(host.blocking_executor, plan, request)).overlays)
        overlays = request.overlays_as(JudgeKindOverlays) if request.overlays is not None else JudgeKindOverlays()
        # Building the kind reads each overlaid judge config from the store, so it is built off the loop.
        kind = await run_blocking(
            host.blocking_executor,
            judge_kind,
            host.storage,
            host.completion_clients("a judge campaign"),
            model=model,
            scope_id=request.scope_id,
            failure_describer=host.failure_describer,
            overlays=overlays,
        )
        teardown = contextlib.AsyncExitStack()
        teardown.push_async_callback(kind.aclose)
        # The template's cases are a store read, so they are read off the loop.
        cases = request.cases_or(
            await run_blocking(
                host.blocking_executor, _template_cases, host.storage, request.template, request.scope_id
            )
        )
        return await launch_run(
            launching,
            request,
            KindWiring(
                kind_factory=lambda _cell: kind,
                subject=SubjectSnapshot(
                    subject_id=request.subject_id,
                    subject_label=request.subject_id,
                    state={},
                    captured_at=launching.clock().isoformat(),
                ),
                test_cases=cases,
                teardown=teardown,
                max_concurrent_cells=kind.max_concurrent_cells,
            ),
        )

    return LaunchableKind(
        launch=launch,
        resolve_subject=_judge_subject,
        unhonoured_launch_arguments=frozenset(
            {"n_variations", "judge_model", "judge_config_ids", "simulator_model", "cassette_mode"}
        ),
        # A judge template is a kind and an intent: its cases carry what each trial reads, so a seed, a tool, a
        # goal check or a rubric on it would be stated and never acted on.
        ignored_template_fields=frozenset(TEMPLATE_FIELDS),
        plan_arm=plan,
        price_largest_call=price_largest_call,
        # The judge under test is called as a judge-role client of the host's factory (built()).
        candidate_role="judge",
    )
