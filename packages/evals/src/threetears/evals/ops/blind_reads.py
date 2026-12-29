"""A host's door onto the blind read: draw one over a campaign's judged outputs, serve its sheet, take answers, have
a declared model read it, and close it.

The second door onto the one core (:mod:`threetears.evals.analysis.blind_read`); the quick path's files are the
first. Nothing here draws, blinds, samples or reads a preference itself: it loads what the core needs from the host's
store, calls the core, and stores what the core returns (a :class:`~threetears.evals.schema.BlindRead`, durable).

**The draw takes no seed.** A caller cannot draw again until an order suits it: the seed is derived from the
population (its digest), the arms, and how many reads were drawn over that population before, and the line says how
many were.

**Who may answer.** A person's answer is recorded as theirs only when the host attests the caller relaying it for
that person (``EvalHost.attests_person``, the check every person's record passes, :func:`~threetears.evals.ops.runs.attested_person`);
otherwise it is refused, 403, and nothing is written. A model's answers enter a read only from the read's own review
job (:func:`keep_review`, called inside the job :func:`blind_read_review` starts, whose id the read records before
the job runs), for the one model the read declared when it was drawn. No action takes a model's answer.

**What a rater is shown gives nothing away.** The sheet (:func:`blind_read_sheet`) carries content, criteria and
slots: no arm, run, result or case id, no judge score, no label key, and no count of who preferred what. A read's line
carries no check, preference or rating until it is closed.

**Close** (:func:`blind_read_close`) stores what the core read, conditionally on the read as loaded, and refuses
every later answer; only then does it write each answer as a rating through :func:`~threetears.evals.run.rate_result`
(a person's as the person's, naming the read and the caller that relayed it; a model's as an agent's, counted nowhere
as a person's), so no rating exists for a read still open. A rating write that fails reaches the caller, and closing
again writes what is missing. A read closed before any rater answered every planned item is closed early, and its
preference is read by the anytime test.

These are the catalogue's operations (``blind_read_create`` and its siblings), called by name through the action
catalogue: none is exported from :mod:`threetears.evals.ops`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, Literal, NamedTuple

from pydantic import Field

from threetears.evals.analysis.blind_read import (
    BLIND_READ_SEED,
    UNITS_OF_ONE_ARM,
    agreed_pairs,
    blind_ratings,
    blind_sheet,
    blind_sitting,
    check_answer,
    close_blind_read,
    draw_blind_read,
    read_preference,
    read_sample,
    share_cases,
    shares_family,
    sitting_order,
)
from threetears.evals.analysis.report.blind_rates import SAME_CASE, StatedRate, blind_rates
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel.declaration import CampaignArm, resolve_control_arm
from threetears.evals.kernel.errors import (
    ConflictError,
    EvalServiceError,
    NotFoundError,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.host.eval_host import EvalHost, PersonOperation
from threetears.evals.kernel.capped_completion import refresh_prices
from threetears.evals.kernel.job_context import running_job
from threetears.evals.kernel.list_pages import (
    LIST_PAGE_SIZE,
    NEXT_DESCRIPTION,
    check_page_limit,
    decode_list_cursor,
    encode_list_cursor,
)
from threetears.evals.kernel.offload import run_blocking, wait_through_cancellation
from threetears.evals.kernel.out_of_run import OutOfRunBudget
from threetears.evals.kernel.remedies import FIND_CAMPAIGN
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import ACTION_JOB_PREFIX, AdmittedJob, JobsStarted
from threetears.evals.ops.read_door import ReadDoor, named_runs, read_seed
from threetears.evals.ops.runs import aspect_labels, attested_person, campaign_read_runs
from threetears.evals.run.blind_review import REVIEWER_PURPOSE, answer_score, answer_sheet, plan_review
from threetears.evals.run.job_work import DEFAULT_ACTION_JOB_BUDGET_S, action_job_work
from threetears.evals.run.ratings import rate_result, rate_unit
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.blind_read import (
    BlindAgreement,
    BlindAnswer,
    BlindArm,
    BlindAsk,
    BlindPreferenceAnswer,
    BlindRead,
    BlindReview,
    BlindReviewerCheck,
    BlindSheet,
    BlindSittingSheet,
    BlindVerdict,
    BlindVerdictTable,
    skip_answers_nothing,
)
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import (
    RESERVED_DIM_IDS,
    CalibrationRating,
    ClaimEvidence,
    EvalResult,
    EvalRun,
    JudgeEvidence,
    RubricDim,
    RubricScale,
    UnitRating,
    rating_holder,
)
from threetears.evals.schema.reading_states import Maker, SampleKind, StateOf

log = get_logger(__name__)

#: The catalogue action that records a person's blind-read answer: its ``Action`` name, and the ``operation`` the host's
#: ``attests_person`` check is asked about.
BLIND_READ_ANSWER_ACTION: Final[PersonOperation] = "blind_read_answer"

#: The catalogue action that records a person's answer to an item of a sitting (several reads on one sheet), and the
#: ``operation`` the host's check is asked about: a host vouches for it apart from a single read's answer.
BLIND_READ_SITTING_ANSWER_ACTION: Final[PersonOperation] = "blind_read_sitting_answer"

#: Where a caller finds a read's id.
FIND_BLIND_READ: Final = "blind_reads_list names this scope's blind reads"

#: What the action that keeps a model's answers is called, as its job records it.
REVIEW_ACTION: Final = "blind_read_review"

#: What a read's answer is written as: a rating of a whole output, or of the one unit an item showed.
type _Rating = CalibrationRating | UnitRating

#: What a caller relaying a person's answer does when the host vouches for no person at all.
_UNCHECKED_REMEDY: Final = (
    "a host that relays people's answers is built with attests_person=<its check>; until then a blind read is "
    "answered on the quick path's page"
)

#: What a caller relaying a person's answer does when the host does not attest it for that person.
_REFUSED_REMEDY: Final = "relay the answer as a caller the host attests for that person"


# --- what the door hands back ----------------------------------------------------------------------------------


class BlindReadRater(EvalBaseModel):
    """One rater's progress through a read: who, a person or a model, and whether what they answered is a random
    sample."""

    rater: str = Field(description="The person as the host names them, or the reviewer model's id.")
    made_by: Maker = Field(description="A person, or a model.")
    sample: SampleKind = Field(
        description="random: the first items of the drawn order. selected: any other set. none: nothing answered."
    )
    answered: int = Field(ge=0, description="The items answered, skips and part-answers included.")
    skipped: int = Field(ge=0, description="How many of them were skipped.")
    partial: int = Field(ge=0, description="How many were answered in part.")


class BlindReadRate(EvalBaseModel):
    """A rate read off a check's counts: of ``of`` answers, ``count``, with its exact 95% interval.

    Exact (Clopper-Pearson): it covers the true rate at least 95% of the time at any count, the few answers a reader
    fails included. The answers are counted as independent; two results of one pair item share a case, which
    ``cases`` on the check states.
    """

    count: int = Field(ge=0)
    of: int = Field(ge=1)
    interval: tuple[float, float] = Field(description="The exact (Clopper-Pearson) 95% interval on count / of.")
    said: str = Field(description="The rate in words, with its count and interval.")


class BlindReadCheck(EvalBaseModel):
    """How the judge's scores stood, on one criterion, against the people who answered a closed read, or against its
    model as one served model: counts, and the rates read off them.

    No kappa, bar, tier or estimate of results still needed (#1208): where one side gave a single verdict a kappa is
    0 or undefined at any agreement, and a read's population is fixed. ``said`` states, in words, where one side gave
    a single verdict and where no rate exists.
    """

    dim: str = Field(description="The criterion.")
    scale: RubricScale = Field(description="pass_fail, or ordinal (1-5).")
    judge_model: str | None = Field(description="The model that served the judge's scores; None where unrecorded.")
    made_by: Maker = Field(description="Whose answers the judge was read against: people's, or a model's.")
    raters: list[str] = Field(description="The people, sorted; or the one model, by id.")
    served_model: str | None = Field(
        description="A model's check: the model that served every answer counted here. None for people."
    )
    results: int = Field(ge=0, description="The distinct results read.")
    cases: int = Field(ge=0, description="The distinct cases those results answer.")
    random_results: int = Field(ge=0, description="How many of the pairs read came from a random sample.")
    agreed: int = Field(ge=0, description="The pairs where the reader and the judge gave the same score.")
    pairs: int = Field(ge=1, description="The (answer, judge score) pairs read.")
    table: BlindVerdictTable = Field(
        description="Every pair, counted by the reader's score (rows) and the judge's (columns): the confusion counts "
        "on pass/fail, the full cross-table on 1-5."
    )
    catch: BlindReadRate | None = Field(
        description="Pass/fail: of the answers the reader failed, how many the judge failed too. Its interval counts "
        "each answer as independent, which several answers on one case are not. None where the reader failed none, or "
        "on 1-5."
    )
    false_fail: BlindReadRate | None = Field(
        description="Pass/fail: of the answers the reader passed, how many the judge failed (the miss the other way), "
        "its interval as `catch`'s. None where the reader passed none, or on 1-5."
    )
    shares_family: bool = Field(description="A model's check only: the model and the judge name one provider.")
    said: list[str] = Field(
        default_factory=list,
        description="Plain statements: a side that gave a single verdict, a rate that does not exist, with why, and that "
        "the intervals count answers on one case as independent, where there are any.",
    )


class BlindReadReviewerCheck(EvalBaseModel):
    """How the read's reviewer model stood against people on the outputs both answered, as counts: the people are the
    reader, the reviewer sits where the judge would."""

    dim: str = Field(description="The criterion.")
    reviewer: str = Field(description="The reviewer model's id.")
    served_model: str | None = Field(description="The model that served the answers counted; None where unrecorded.")
    agreed: int = Field(ge=0, description="The outputs where the person and the reviewer gave the same score.")
    outputs: int = Field(ge=1, description="The outputs both answered on this criterion.")
    table: BlindVerdictTable = Field(description="Every pair, by the person's score (rows) and the reviewer's.")
    catch: BlindReadRate | None = Field(
        description="Pass/fail: of the answers people failed, how many the reviewer failed too; None where none."
    )
    false_fail: BlindReadRate | None = Field(
        description="Pass/fail: of the answers people passed, how many the reviewer failed; None where none."
    )
    said: list[str] = Field(default_factory=list, description="Plain statements, as a check's.")


class BlindReadPreference(EvalBaseModel):
    """Which of a pair the people (together) or a model preferred over a closed read, and whether that separates."""

    made_by: Maker
    raters: list[str]
    served_model: str | None = Field(
        description="A model's preference: the model that served every answer it is read over; one preference per "
        "served model, never pooled. None for people, and where the served model was not recorded."
    )
    control: str = Field(description="The control arm, by its key.")
    candidate: str = Field(description="The candidate arm, by its key.")
    planned: int = Field(ge=0, description="The items the preference was planned over, fixed at the draw.")
    answered: int = Field(ge=0, description="How many of those the rater furthest along answered.")
    items: int = Field(ge=0, description="The pair items carrying a preference.")
    prefer_candidate: int = Field(ge=0)
    prefer_control: int = Field(ge=0)
    ties: int = Field(ge=0)
    missing: int = Field(ge=0, description="Planned pair items answered with no preference: skipped or left blank.")
    random: bool = Field(description="Whether every rater behind it answered a random sample.")
    test: str = Field(
        description="exact_sign (one rater), bounded_share (several), or anytime (a read closed early: valid at any "
        "stop)."
    )
    p: float | None
    verdict: Literal["improved", "regressed", "not_separated"] | None = Field(
        description="The candidate shown better or worse, or not told apart; None where not read, and state says why."
    )
    state: StateOf | None = Field(description="Why it was not read, where it was not.")


class BlindReadLine(EvalBaseModel):
    """A blind read as its door reads it: what was drawn, who has answered how far, and once closed what it found.

    While the read is open it names no result and carries no check, preference or rating. A closed read takes no answer,
    so its line may name one: the result of each rating not stored, where a person finds it.
    """

    read_id: str
    name: str
    campaign_id: str | None
    arms: list[BlindArm] = Field(description="The control (and candidate) drawn over, each with its runs.")
    criteria: list[str] = Field(description="The criteria asked, by dimension.")
    ask: list[BlindAsk]
    reviewer: str | None = Field(description="The model declared to read it, by id; None for none.")
    review_job_id: str | None = Field(description="The review's job, to poll with job_poll; None until started.")
    cases: int = Field(ge=0, description="The cases in the drawn order: one item each.")
    planned_items: int = Field(ge=0, description="The items the preference is planned over.")
    excluded: dict[str, int] = Field(description="Cases left out of the order or its pairs, by reason.")
    earlier_reads: int = Field(
        ge=0, description="How many blind reads over the same outputs and arms were drawn before this one."
    )
    raters: list[BlindReadRater] = Field(description="Each rater so far, with their sample.")
    closed_at: str | None
    closed_by: str | None
    closed_early: bool = Field(description="Closed before any rater answered every planned item.")
    checks: list[BlindReadCheck] = Field(default_factory=list, description="Once closed: the judge's checks.")
    reviewer_checks: list[BlindReadReviewerCheck] = Field(
        default_factory=list, description="Once closed: the reviewer model against people, on what both answered."
    )
    not_checked: dict[str, list[str]] = Field(
        default_factory=dict, description="Once closed: each model whose answers check nothing, with why."
    )
    preferences: list[BlindReadPreference] = Field(default_factory=list, description="Once closed: the preferences.")
    reviews: list[BlindReview] = Field(default_factory=list, description="Each model reading: its calls and cost.")
    ratings_written: int = Field(default=0, ge=0, description="On the close's own line: the ratings it wrote.")
    ratings_not_written: list[str] = Field(
        default_factory=list, description="On the close's own line: each rating it did not write, with why."
    )
    ratings_stored: int | None = Field(
        default=None,
        ge=0,
        description="On a closed read's own line (blind_read_get): how many of its answers' ratings the store holds, "
        "counted as it is read. None on an open read, and in a listing or a close's answer, which count none.",
    )
    ratings_missing: list[str] = Field(
        default_factory=list,
        description="Beside ratings_stored: each rating the store does not hold, by its rater, criterion and result. "
        "Closing the read again (blind_read_close) writes those that can be written.",
    )


class BlindReadListing(EvalBaseModel):
    """One page of a scope's blind reads, oldest first."""

    reads: list[BlindReadLine]
    next: str | None = Field(description=NEXT_DESCRIPTION)


# --- reading the store -----------------------------------------------------------------------------------------


def _same_population(read: BlindRead, other: BlindRead) -> bool:
    return other.draw.population_digest == read.draw.population_digest and sorted(
        arm.key for arm in other.arms
    ) == sorted(arm.key for arm in read.arms)


#: How a blind read is stored, claimed and refused, by the steps it shares with a claim read's door.
_DOOR: Final = ReadDoor[BlindRead](
    noun="blind read",
    find=FIND_BLIND_READ,
    redraw="draw another read over the same outputs (blind_read_create)",
    load=lambda storage, read_id, scope_id: storage.load_blind_read_with_etag(read_id, scope_id),
    save=lambda storage, read, etag: storage.save_blind_read(read, if_match=etag),
    same_population=_same_population,
    work="review",
    job_field="review_job_id",
    get="blind_read_get",
)


def _line(read: BlindRead, earlier: int, **close: object) -> BlindReadLine:
    keys = list(dict.fromkeys((answer.rater, answer.made_by) for answer in read.answers))
    raters = []
    for rater, kind in keys:
        sample = read_sample(read, rater, kind)
        raters.append(
            BlindReadRater(
                rater=rater,
                made_by=kind,
                sample=sample.sample,
                answered=sample.answered,
                skipped=sample.skipped,
                partial=sample.partial,
            )
        )
    report = read.report if read.closed_at is not None else None
    checks = [_check(entry) for entry in (report.agreement if report is not None else [])]
    preferences = [
        BlindReadPreference(
            made_by=entry.anchor,
            raters=list(entry.anchor_names),
            served_model=entry.served_model,
            control=entry.control,
            candidate=entry.candidate,
            planned=entry.planned,
            answered=entry.answered,
            items=entry.items,
            prefer_candidate=entry.prefer_candidate,
            prefer_control=entry.prefer_control,
            ties=entry.ties,
            missing=entry.missing,
            random=entry.random,
            test=entry.test,
            p=entry.p,
            verdict=entry.verdict,
            state=entry.state,
        )
        # Its p and verdict are read off its stored counts here, by the computation a close reads them by (#1236).
        for entry in (read_preference(stored) for stored in (report.preferences if report is not None else []))
    ]
    return BlindReadLine(
        read_id=read.id,
        name=read.name,
        campaign_id=read.campaign_id,
        arms=list(read.arms),
        criteria=[dim.name for dim in read.criteria],
        ask=list(read.ask),
        reviewer=read.reviewer,
        review_job_id=f"{ACTION_JOB_PREFIX}{read.review_job_id}" if read.review_job_id is not None else None,
        cases=len(read.items),
        planned_items=read.draw.planned_items,
        excluded=dict(read.draw.excluded),
        earlier_reads=earlier,
        raters=raters,
        closed_at=read.closed_at,
        closed_by=read.closed_by,
        closed_early=read.closed_early,
        checks=checks,
        reviewer_checks=[_reviewer_check(check) for check in (report.reviewer_checks if report is not None else [])],
        not_checked=dict(report.not_checked) if report is not None else {},
        preferences=preferences,
        reviews=list(read.reviews),
        **close,  # type: ignore[arg-type]
    )


def _rate(rate: StatedRate | None) -> BlindReadRate | None:
    """A rate as the door serves it, in the words every door says it in (:func:`blind_rates`)."""
    if rate is None:
        return None
    return BlindReadRate(count=rate.count, of=rate.of, interval=rate.interval, said=rate.said)


def _rates(
    table: BlindVerdictTable, reader: str, judge: str
) -> tuple[BlindReadRate | None, BlindReadRate | None, list[str]]:
    """The catch rate and the false-fail rate read off a stored table, and the plain statements beside them.

    ``reader`` and ``judge`` are how the statements name the two sides.
    """
    rates = blind_rates(table, reader=reader, judge=judge)
    return _rate(rates.catch), _rate(rates.false_fail), rates.said


def _check(entry: BlindAgreement) -> BlindReadCheck:
    """A stored agreement as the door serves it: its counts, and the rates read off them on load."""
    catch, false_fail, said = _rates(entry.table, "the reader", "the judge")
    if entry.pairs > entry.cases and (catch or false_fail) is not None:
        said = [*said, SAME_CASE]
    return BlindReadCheck(
        dim=entry.dim,
        scale=entry.scale,
        judge_model=entry.judge_model,
        made_by=entry.anchor,
        raters=list(entry.anchor_names),
        served_model=entry.served_model,
        results=entry.results,
        cases=entry.cases,
        random_results=entry.random_pairs,
        agreed=agreed_pairs(entry.table),
        pairs=entry.pairs,
        table=entry.table,
        catch=catch,
        false_fail=false_fail,
        shares_family=entry.anchor == "model" and shares_family(entry.anchor_names[0], entry.judge_model),
        said=said,
    )


def _reviewer_check(check: BlindReviewerCheck) -> BlindReadReviewerCheck:
    """A stored reviewer check as the door serves it: counts, and the rates read off them on load."""
    catch, false_fail, said = _rates(check.table, "people", "the reviewer")
    return BlindReadReviewerCheck(
        dim=check.dim,
        reviewer=check.reviewer,
        served_model=check.served_model,
        agreed=agreed_pairs(check.table),
        outputs=check.outputs,
        table=check.table,
        catch=catch,
        false_fail=false_fail,
        said=said,
    )


def _line_of(host: EvalHost, read: BlindRead, **close: object) -> BlindReadLine:
    """The read's line. Only a read stored before reads kept how many came before it loads the scope's others."""
    earlier = read.earlier_reads
    if earlier is None:
        earlier = _DOOR.earlier(host.storage.query_blind_reads(read.scope_id), read)
    return _line(read, earlier, **close)


# --- the draw --------------------------------------------------------------------------------------------------


def _arm_keys(arm: CampaignArm) -> frozenset[str]:
    """Every variant key an arm's results may carry under this build."""
    return frozenset({arm.variant_key, *resolve_control_arm(arm).variant_keys})


def _named_arm(arms: Sequence[CampaignArm], named: str, campaign_id: str) -> CampaignArm:
    """The arm a caller named, by variant key or label.

    :raises ValidationFailedError: None of the campaign's arms.
    """
    arm = next((each for each in arms if each.variant_key == named), None) or next(
        (each for each in arms if each.label == named), None
    )
    if arm is None:
        raise ValidationFailedError(
            f"campaign {campaign_id} has no arm {named!r}",
            remedy=f"name one of its arms by label or variant key: {[each.label for each in arms]}",
        )
    return arm


class _Drawn(NamedTuple):
    """What a campaign read is drawn over: its arms and their results, the aspect's label where one was named, and
    the remedy a read over runs of more than one template gives (name an aspect, where the campaign has several)."""

    arms: list[BlindArm]
    results: list[EvalResult]
    aspect: str | None
    one_template: str


def _campaign_arms(
    host: EvalHost, campaign_id: str, scope_id: str, candidate: str | None, aspect: str | None
) -> _Drawn:
    """The campaign's control (and the named candidate) as arms, each with the runs holding its results, over every
    run of the campaign or over the named aspect's. An exploratory campaign's reference stands where a control would:
    it is the arm the screen reads the others beside, and a pair read of a candidate against it is how a person judges
    what the screen kept.

    :return: The arms, their results, the aspect's label, and the remedy for runs of more than one template.
    :raises NotFoundError: No such campaign, or a run it names is gone.
    :raises ValidationFailedError: It names no control or reference; the candidate is none of its arms, or is that
        arm; no aspect of the name; a run holds results of both arms; an arm has no run.
    """
    campaign = host.storage.load_campaign(campaign_id, scope_id)
    if campaign is None:
        raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
    bundle = assemble_campaign_bundle(host, campaign_id, scope_id)
    control = next((arm for arm in bundle.arms if arm.role == "control" or arm.reference), None)
    if control is None:
        raise ValidationFailedError(
            f"campaign {campaign_id} names no control or reference, so a blind read has no arm to draw over",
            remedy=(
                "name the control arm (campaign_update, control_from_run_id), or on an exploratory campaign mark its "
                "reference (campaign_update, campaign_arms with reference: true); or draw over runs (run_ids)"
            ),
        )
    baseline = "control" if control.role == "control" else "reference"
    chosen: list[tuple[CampaignArm, Literal["control", "candidate"]]] = [(control, "control")]
    if candidate is not None:
        arm = _named_arm(bundle.arms, candidate, campaign_id)
        if arm.variant_key == control.variant_key:
            raise ValidationFailedError(
                f"{arm.label} is the campaign's {baseline}, and a pair read is a candidate against it",
                remedy=f"name a candidate arm, or none for a read of the {baseline}'s outputs alone",
            )
        chosen.append((arm, "candidate"))
    results: list[EvalResult] = []
    runs_of: dict[str, list[str]] = {arm.variant_key: [] for arm, _ in chosen}
    label, run_ids = campaign_read_runs(campaign, aspect)
    for run in named_runs(host, run_ids, scope_id):
        held = host.storage.query_eval_results_by_run(run.id, scope_id)
        holders = {arm.variant_key for arm, _ in chosen if any(r.variant_key in _arm_keys(arm) for r in held)}
        if len(holders) > 1:
            raise ValidationFailedError(
                f"run {run.id} holds results of both arms, so its outputs cannot be told apart by arm",
                remedy="draw over runs that each hold one arm (run_ids), or split the run's arms into runs of their own",
            )
        if holders:
            (key,) = holders
            runs_of[key].append(run.id)
            results.extend(held)
    arms = []
    for arm, role in chosen:
        if not runs_of[arm.variant_key]:
            where = f" on aspect {label!r}" if label is not None else ""
            raise ValidationFailedError(
                f"arm {arm.label} of campaign {campaign_id} has no run holding its results{where}",
                remedy=f"add the arm's runs to the campaign{where} (campaign_runs_add), then draw",
            )
        arms.append(BlindArm(key=arm.variant_key, role=role, run_ids=runs_of[arm.variant_key]))
    several = label is None and len(campaign.aspects) > 1
    remedy = (
        f"name one of the campaign's aspects (read_aspect): {aspect_labels(campaign)}"
        if several
        else "draw over runs of one template"
    )
    return _Drawn(arms, results, label, remedy)


def _run_arm(host: EvalHost, run_ids: Sequence[str], scope_id: str) -> tuple[list[BlindArm], list[EvalResult]]:
    """Runs of one arm as the read's one arm, keyed by the variant key their results share.

    :raises NotFoundError: A run is not stored.
    :raises ValidationFailedError: Their results carry more than one variant key, or none.
    """
    results: list[EvalResult] = []
    for run in named_runs(host, run_ids, scope_id):
        results.extend(host.storage.query_eval_results_by_run(run.id, scope_id))
    keys = sorted({result.variant_key for result in results})
    if len(keys) != 1:
        raise ValidationFailedError(
            f"the runs hold results of {len(keys)} arms, and a read over runs is over one",
            remedy="name runs of one arm, or the campaign and its candidate (campaign_id, candidate) for a pair read",
        )
    return [BlindArm(key=keys[0], role="control", run_ids=list(dict.fromkeys(run_ids)))], results


def _criteria(
    host: EvalHost,
    runs: Sequence[EvalRun],
    results: Sequence[EvalResult],
    scope_id: str,
    named: Sequence[str] | None,
    one_template: str,
) -> tuple[list[RubricDim], bool]:
    """The criteria asked, as the runs' one template words them, or else the scope's criteria catalogue, and whether
    they are unit dimensions (``EvalTemplate.unit_rubric``), whose read shows one unit an item.

    Named, those; else every criterion the results were judged on whole, and the unit dimensions where there is none. A
    read asks one kind or the other, since an item shows one text. ``one_template`` is the remedy when the runs ran
    more than one template: over a campaign of several aspects, to name one.

    :raises ValidationFailedError: The runs ran more than one template; a criterion is worded by neither; unit
        dimensions are named beside criteria of whole outputs; or nothing was judged.
    :raises NotFoundError: The template is gone.
    """
    judged = {score.dim for result in results for score in result.rubric_scores if score.dim not in RESERVED_DIM_IDS}
    judged_units = {dim for result in results for dim in result.unit_scores}
    templates = sorted({run.template_id for run in runs if run.template_id})
    if len(templates) > 1:
        raise ValidationFailedError(
            f"the read's runs ran {len(templates)} templates, and a read asks one rubric's criteria",
            remedy=one_template,
        )
    rubric: dict[str, RubricDim] = {}
    unit_rubric: dict[str, RubricDim] = {}
    if templates:
        template = host.storage.load_template(templates[0], scope_id)
        if template is None:
            raise NotFoundError("template", templates[0], remedy="templates_list names this scope's templates")
        rubric = {dim.name: dim for dim in template.rubric}
        unit_rubric = {dim.name: dim for dim in template.unit_rubric}
    wanted = list(dict.fromkeys(named)) if named is not None else sorted(judged) or sorted(judged_units)
    per_unit = [name for name in wanted if name not in rubric and (name in unit_rubric or name in judged_units)]
    if per_unit and len(per_unit) < len(wanted):
        whole = [name for name in wanted if name not in per_unit]
        raise ValidationFailedError(
            f"a blind read's item shows one text, and {per_unit} are judged on one unit of an output while {whole} are "
            "judged on the whole of it",
            remedy=f"draw two reads, one with criteria {whole} and one with criteria {per_unit}",
        )
    found: list[RubricDim] = []
    for name in wanted:
        dim = rubric.get(name) or unit_rubric.get(name)
        if dim is None and (catalogued := host.storage.load_active_rubric_dim(name, scope_id)) is not None:
            dim = catalogued.dim
        if dim is None:
            raise ValidationFailedError(
                f"neither the runs' template nor the scope's criteria word {name!r}, so a rater has no question",
                remedy=f"name criteria the runs were judged on and the template words: {sorted([*rubric, *unit_rubric]) or sorted(judged | judged_units)}",
            )
        found.append(dim)
    if not found:
        raise ValidationFailedError(
            "the read's runs were judged on no criterion, so a rater has nothing to answer",
            remedy="judge the runs, then draw",
        )
    return found, bool(per_unit)


def _seed(digest: str, arms: Sequence[BlindArm], earlier: int) -> int:
    """The seed of the next read over a population: its digest, its arms and how many were drawn over it before."""
    keys = "|".join(sorted(f"{arm.role}:{arm.key}" for arm in arms))
    return read_seed("blind-read-seed", digest, keys, earlier=earlier)


def refuse_a_draw_not_over_one_source(
    campaign_id: str | None, run_ids: Sequence[str] | None, *, candidate: str | None, aspect: str | None
) -> None:
    """Refuse a draw naming neither or both of its sources, or a campaign's arm or aspect without the campaign:
    :func:`blind_read_create`'s rule over its arguments, which ``blind_read_create``'s parameters hold too.

    :raises ValidationFailedError: Neither or both of ``campaign_id`` and ``run_ids``; a candidate or an aspect without
        a campaign.
    """
    if (campaign_id is None) == (run_ids is None):
        raise ValidationFailedError(
            "a blind read is drawn over a campaign (campaign_id) or over runs (run_ids), one of the two",
            remedy=(
                "name the campaign, a candidate for a pair read and an aspect to read one of its aspects; or the runs "
                "of one arm"
            ),
        )
    if campaign_id is None and candidate is not None:
        raise ValidationFailedError(
            "a candidate is an arm of a campaign, and the read names none",
            remedy="name the campaign (campaign_id) with the candidate",
        )
    if campaign_id is None and aspect is not None:
        raise ValidationFailedError(
            "an aspect is part of a campaign, and the read names none",
            remedy="name the campaign (campaign_id) with the aspect, or the runs alone",
        )


def blind_read_create(
    host: EvalHost,
    scope_id: str,
    *,
    created_by: str,
    campaign_id: str | None = None,
    run_ids: Sequence[str] | None = None,
    candidate: str | None = None,
    aspect: str | None = None,
    criteria: Sequence[str] | None = None,
    planned_items: int | None = None,
    name: str | None = None,
    reviewer: str | None = None,
) -> BlindReadLine:
    """Draw a blind read over a campaign's control or reference (and a candidate), or over runs of one arm, and store
    it.

    No seed is taken: it is derived from the population, the arms and how many reads were drawn over them before,
    which the line states (``earlier_reads``). A reviewer model is declared here or never, and is refused when it is
    the judge's own model, whose answers would repeat the judge.

    :param host: The host whose store holds the runs.
    :param scope_id: The caller's scope.
    :param created_by: Who drew it.
    :param campaign_id: The campaign whose control or reference (and candidate) the read is over; or None with
        ``run_ids``.
    :param run_ids: Runs of one arm, for a read of their outputs alone; or None with ``campaign_id``.
    :param candidate: The candidate arm of the campaign, by label or variant key, for a pair read; None for singles.
    :param aspect: The one aspect of the campaign the read is over, by label or printed short name; None for every
        run of the campaign. An aspect is one template, so a read over one asks one rubric.
    :param criteria: The criteria asked, by dimension; None for every criterion of the runs' rubric. Unit dimensions
        (``EvalTemplate.unit_rubric``) are asked alone, over one arm: an item is then one unit, one drawn per case.
    :param planned_items: The items the preference is read over; None for the population, up to 30.
    :param name: What the read is called; None names it after the campaign or the runs.
    :param reviewer: A model to read the sheet as a reference reviewer, by id; None for none.
    :return: The read as stored.
    :raises ValidationFailedError: Neither or both of ``campaign_id`` and ``run_ids``; a candidate or an aspect
        without a campaign; no aspect of the name; runs of more than one template (over a campaign of several aspects,
        the remedy names them); the arms or criteria cannot be read (see the helpers); no case where every arm has a judged answer
        with stored evidence; unit dimensions named with criteria of whole outputs, or with a candidate; the reviewer is
        the judge's own model.
    :raises NotFoundError: A campaign, run or template named is not stored.
    :raises ConflictError: Another read over the same population was drawn at the same moment; ask again.
    """
    refuse_a_draw_not_over_one_source(campaign_id, run_ids, candidate=candidate, aspect=aspect)
    if campaign_id is not None:
        drawn = _campaign_arms(host, campaign_id, scope_id, candidate, aspect)
    else:
        assert run_ids is not None
        drawn = _Drawn(*_run_arm(host, run_ids, scope_id), None, "draw over runs of one template")
    asked = _asked(host, scope_id, [drawn], criteria, reviewer)
    on = f", aspect {drawn.aspect}" if drawn.aspect is not None else ""
    label = name or (f"blind read of campaign {campaign_id}{on}" if campaign_id else "blind read")
    read = _draw_over(
        host,
        scope_id,
        _mine(drawn),
        asked,
        drawn.arms,
        created_by=created_by,
        name=label,
        campaign_id=campaign_id,
        planned_items=planned_items,
        reviewer=reviewer,
    )
    host.storage.save_blind_read(read, create_only=True)
    log.info("eval.blind_read_create read=%s scope=%s by=%s cases=%d", read.id, scope_id, created_by, len(read.items))
    return _line_of(host, read)


def _mine(drawn: _Drawn) -> list[EvalResult]:
    """The results of the drawn arms' runs."""
    return [result for result in drawn.results if any(result.eval_run_id in arm.run_ids for arm in drawn.arms)]


class _Asked(NamedTuple):
    """What a read asks, and of what: its criteria, and the stored evidence of the results it is drawn over."""

    criteria: list[RubricDim]
    evidence: Mapping[str, JudgeEvidence]
    #: Each result's claim evidence, whose units are shown, where the criteria are unit dimensions; None otherwise.
    units: Mapping[str, ClaimEvidence] | None


def _asked(
    host: EvalHost,
    scope_id: str,
    draws: Sequence[_Drawn],
    criteria: Sequence[str] | None,
    reviewer: str | None,
) -> _Asked:
    """The criteria asked over every drawn arm's runs, and the stored evidence of their results.

    :raises ValidationFailedError: The criteria cannot be read (:func:`_criteria`); they are unit dimensions, and the
        read is over two arms; the reviewer is the judge's own
        model, whose answers would repeat the judge and check nothing.
    """
    results = list({result.id: result for drawn in draws for result in _mine(drawn)}.values())
    runs = named_runs(host, [run_id for drawn in draws for arm in drawn.arms for run_id in arm.run_ids], scope_id)
    asked, of_units = _criteria(host, runs, results, scope_id, criteria, draws[0].one_template)
    if of_units and any(len(drawn.arms) > 1 for drawn in draws):
        raise ValidationFailedError(
            UNITS_OF_ONE_ARM,
            remedy=(
                "draw it with no candidate, over the campaign's control or reference, and over a candidate by its own "
                "runs (run_ids); compare arms on criteria of whole outputs"
            ),
        )
    names = {dim.name for dim in asked}
    judges = {run.judge_model for run in runs} | {
        score.served_model
        for result in results
        for score in (
            *result.rubric_scores,
            *(unit.score for held in result.unit_scores.values() for unit in held.units if unit.score is not None),
        )
        if score.dim in names
    }
    if reviewer is not None and reviewer in judges:
        raise ValidationFailedError(
            f"{reviewer} is the judge's own model, so its answers would repeat the judge and check nothing",
            remedy="declare a reviewer of another model, or none",
        )
    result_ids = [result.id for result in results]
    if not of_units:
        return _Asked(asked, host.storage.load_judge_evidence(result_ids, scope_id), None)
    stored = host.storage.load_unit_evidence(result_ids, scope_id)
    return _Asked(
        asked,
        {result_id: evidence for result_id, (evidence, _) in stored.items()},
        {result_id: cut for result_id, (_, cut) in stored.items()},
    )


def _draw_over(
    host: EvalHost,
    scope_id: str,
    results: Sequence[EvalResult],
    asked: _Asked,
    arms: Sequence[BlindArm],
    *,
    created_by: str,
    name: str,
    campaign_id: str | None,
    planned_items: int | None,
    reviewer: str | None,
) -> BlindRead:
    """Draw a read over ``results`` under the seed its population, arms and earlier draws give; not stored.

    :return: The read, which keeps how many reads were drawn over the same population before.
    :raises ValidationFailedError: No case has a judged answer with stored evidence from every arm.
    """

    def draw(seed: int) -> BlindRead:
        return draw_blind_read(
            results,
            asked.evidence,
            asked.criteria,
            arms,
            scope_id=scope_id,
            created_by=created_by,
            name=name,
            seed=seed,
            campaign_id=campaign_id,
            planned_items=planned_items,
            units=asked.units,
        )

    probe = draw(BLIND_READ_SEED)
    if not probe.items:
        raise ValidationFailedError(
            "no case has a judged answer with stored evidence from every arm on every criterion asked, so there is "
            f"nothing to read (left out: {probe.draw.excluded or 'no case at all'})",
            remedy="judge the runs on the criteria asked, or ask fewer criteria",
        )
    stored = host.storage.query_blind_reads(scope_id)
    earlier = _DOOR.drawn_over(stored, probe)
    read = draw(_seed(probe.draw.population_digest, arms, earlier))
    return read.model_copy(update={"earlier_reads": earlier, "reviewer": reviewer})


# --- the sheet and a person's answer ---------------------------------------------------------------------------


def blind_read_sheet(host: EvalHost, read_id: str, scope_id: str, *, rater: str | None = None) -> BlindSheet:
    """The read's sheet: what a rater is shown, and nothing else. No arm, run, result or case id, no judge score, no
    label key, and nothing of what anyone answered but the named rater's own progress.

    :param host: The host whose store holds the read.
    :param read_id: The read.
    :param scope_id: The caller's scope.
    :param rater: Whose progress to give (``answered``, ``next``), as their answers name them; None for none.
    :return: The sheet.
    :raises NotFoundError: No such read.
    """
    read, _ = _DOOR.loaded(host, read_id, scope_id)
    return blind_sheet(read, rater=rater, label_keys=False)


#: What a person whose answer a blind read refuses does instead.
_ANSWER_REMEDY: Final = "answer what the item's sheet asks, or skip it"


def refuse_a_skip_that_answers(
    item: str, *, skipped: bool, verdicts: Mapping[str, str] | None, prefer: str | None
) -> None:
    """Refuse a skip that carries a verdict or a preference, as the answer stored (:class:`BlindAnswer`) refuses it:
    the rule over a person's answer that its arguments alone decide, which every answering action's parameters hold.

    :raises ValidationFailedError: ``skipped`` with a verdict or a preference.
    """
    try:
        skip_answers_nothing(item, skipped=skipped, answered=bool(verdicts) or prefer is not None)
    except ValueError as unasked:
        raise ValidationFailedError(str(unasked), remedy=_ANSWER_REMEDY) from unasked


def blind_read_answer(
    host: EvalHost,
    read_id: str,
    scope_id: str,
    *,
    collected_by: str,
    person: str,
    item: str,
    verdicts: Mapping[str, str] | None = None,
    prefer: BlindPreferenceAnswer | None = None,
    skipped: bool = False,
    reason: str = "",
    operation: PersonOperation = BLIND_READ_ANSWER_ACTION,
) -> BlindReadLine:
    """Record a person's answer to one item, relayed by a caller the host attests for them.

    The host is asked first (``EvalHost.attests_person``); without its word nothing is read or written. The person's
    earlier answer to the same item is replaced. A model's answer never comes through here (:func:`keep_review`).

    :param host: The host whose check attests the person.
    :param read_id: The read.
    :param scope_id: The caller's scope.
    :param collected_by: The calling identity relaying the answer, as the host resolved it.
    :param person: Whose answer it is, in the caller's spelling.
    :param item: The item answered, as the sheet names it.
    :param verdicts: A verdict per criterion per output shown, keyed ``<slot>/<criterion>`` (``A/answer.grounded``),
        each the answer as the sheet's levels word it: pass or fail, or 1 to 5. None for a skip.
    :param prefer: Of a pair: the better slot, or tie.
    :param skipped: The person passed on the item; then no verdict or preference.
    :param reason: The person's own words for the answer, where given.
    :param operation: The catalogue action the caller called, which the host's check is asked about: this one's
        own, or ``label_queue_rate`` when the label queue answers a read's item through it.
    :return: The read as stored, with the person's progress; no check, preference or tally while it is open.
    :raises EvalServiceError: Status 403: the host supplies no ``attests_person``, or does not attest this caller for
        this person; nothing is written.
    :raises NotFoundError: No such read.
    :raises ConflictError: The read is closed; or other answers kept landing as this one was written.
    :raises ValidationFailedError: The answer is not one the item asks.
    """
    _, answered = record_blind_answer(
        host,
        read_id,
        scope_id,
        collected_by=collected_by,
        person=person,
        item=item,
        verdicts=verdicts,
        prefer=prefer,
        skipped=skipped,
        reason=reason,
        operation=operation,
    )
    return _line_of(host, answered)


def record_blind_answer(
    host: EvalHost,
    read_id: str,
    scope_id: str,
    *,
    collected_by: str,
    person: str,
    item: str,
    verdicts: Mapping[str, str] | None,
    prefer: BlindPreferenceAnswer | None,
    skipped: bool,
    reason: str,
    operation: PersonOperation,
) -> tuple[str, BlindRead]:
    """Record a person's answer as :func:`blind_read_answer` does, for a door that needs the name it was recorded under.

    :return: The host's own name for the person, which the answer holds, and the read as stored.
    :raises EvalServiceError: As :func:`blind_read_answer`, with the rest of what it raises.
    """
    canonical = attested_person(
        host,
        scope_id=scope_id,
        collected_by=collected_by,
        person=person,
        operation=operation,
        what="blind-read answer",
        unchecked_remedy=_UNCHECKED_REMEDY,
        refused_remedy=_REFUSED_REMEDY,
    )
    answered = _record_answer(
        host,
        read_id,
        scope_id,
        canonical=canonical,
        collected_by=collected_by,
        item=item,
        verdicts=verdicts,
        prefer=prefer,
        skipped=skipped,
        reason=reason,
    )
    return canonical, answered


def _record_answer(
    host: EvalHost,
    read_id: str,
    scope_id: str,
    *,
    canonical: str,
    collected_by: str,
    item: str,
    verdicts: Mapping[str, str] | None,
    prefer: BlindPreferenceAnswer | None,
    skipped: bool,
    reason: str,
) -> BlindRead:
    """Write an attested person's answer to one item, replacing their earlier one, and return the read as stored.

    :raises NotFoundError: No such read.
    :raises ConflictError: The read is closed; or other answers kept landing as this one was written.
    :raises ValidationFailedError: The answer is not one the item asks.
    """

    def apply(read: BlindRead) -> BlindRead:
        _DOOR.refuse_closed(read, "answer")
        try:
            answer = BlindAnswer(
                item=item,
                rater=canonical,
                made_by="person",
                collected_by=collected_by,
                verdicts=_verdicts(read, verdicts or {}, reason),
                prefer=prefer,
                skipped=skipped,
            )
            check_answer(read, answer)
        except ValueError as unasked:
            # A pydantic ValidationError is a ValueError too: a skip carrying an answer is refused the same way.
            raise ValidationFailedError(str(unasked), remedy=_ANSWER_REMEDY) from unasked
        kept = [
            each
            for each in read.answers
            if not (each.item == item and each.rater == canonical and each.made_by == "person")
        ]
        return read.model_copy(update={"answers": [*kept, answer]})

    return _DOOR.rewrite(host, read_id, scope_id, apply)


# --- a sitting: one sheet over several reads -------------------------------------------------------------------


class BlindSittingProgress(EvalBaseModel):
    """Where a person stands in a sitting after an answer: how far, and the next item. It names no read per item."""

    read_ids: list[str] = Field(description="The reads sat together, sorted.")
    person: str = Field(description="Whose progress it is, as the host names them.")
    answered: int = Field(ge=0, description="The sitting's items this person has answered, skips included.")
    items: int = Field(ge=0, description="The sitting's items.")
    next: str | None = Field(description="The first item in the sitting's order this person has not answered.")


def _sat(host: EvalHost, read_ids: Sequence[str], scope_id: str) -> list[BlindRead]:
    """The reads of a sitting, read together into one sheet. A closed read stays in the sitting, and its items leave
    the sheet.

    :raises NotFoundError: A read named is not stored.
    :raises ValidationFailedError: The reads cannot be sat together (:func:`sitting_order`).
    """
    reads = [_DOOR.loaded(host, read_id, scope_id)[0] for read_id in read_ids]
    try:
        sitting_order(reads)
    except ValueError as refused:
        raise ValidationFailedError(
            str(refused),
            remedy=(
                "sit together the reads one sitting drew (blind_read_sitting_create): they share no case and ask the "
                "same criteria"
            ),
        ) from refused
    return reads


class BlindSittingDrawn(EvalBaseModel):
    """A sitting as drawn: its reads, one per candidate, each over its own share of the cases."""

    read_ids: list[str] = Field(description="The reads sat together, sorted: what names the sitting.")
    reads: list[BlindReadLine] = Field(description="Each candidate's read, in the order the candidates were named.")


def blind_read_sitting_create(
    host: EvalHost,
    scope_id: str,
    *,
    created_by: str,
    campaign_id: str,
    candidates: Sequence[str],
    aspect: str | None = None,
    criteria: Sequence[str] | None = None,
    planned_items: int | None = None,
    name: str | None = None,
    reviewer: str | None = None,
) -> BlindSittingDrawn:
    """Draw a sitting: one pair read of the control (or reference) against each named candidate, each over its own
    disjoint share of the cases every candidate can be read on, and store them.

    The shares are what keep the sitting blind: sat together, reads over one population would show a case once per
    candidate beside the same control output, and a rater who recognised the repeated text would know which slot is
    the control. So each case is shown once in the sitting, and each candidate is read on about ``1/k`` of the cases
    (:func:`~threetears.evals.analysis.blind_read.share_cases`: a seeded, balanced deal, so each share is a random
    sample). Each read is an ordinary pair read with its own seed, planned length, preference and close.

    :param host: The host whose store holds the runs.
    :param scope_id: The caller's scope.
    :param created_by: Who drew it.
    :param campaign_id: The campaign whose control or reference the candidates are read against.
    :param candidates: Two or more candidate arms, by label or variant key.
    :param aspect: The one aspect of the campaign, by label or printed name; None for every run.
    :param criteria: The criteria asked, by dimension; None for every criterion of the runs' rubric.
    :param planned_items: The items each candidate's preference is read over; None for its share, up to 30.
    :param name: What the reads are called; None names them after the campaign. One name for all, so the sheet's
        name says nothing of the candidates.
    :param reviewer: A model to read every read's sheet as a reference reviewer, by id; None for none.
    :return: The reads drawn.
    :raises ValidationFailedError: Fewer than two candidates, or one named twice; the arms or criteria cannot be read
        (as :func:`blind_read_create`); fewer cases every candidate can be read on than candidates.
    :raises NotFoundError: A campaign, run or template named is not stored.
    :raises ConflictError: Another read over the same population was drawn at the same moment; ask again.
    """
    draws = [_campaign_arms(host, campaign_id, scope_id, candidate, aspect) for candidate in candidates]
    keys = [drawn.arms[1].key for drawn in draws]
    if len(draws) < 2 or len(set(keys)) < len(keys):
        raise ValidationFailedError(
            f"a sitting reads two candidates or more, each once; {len(set(keys))} distinct were named",
            remedy="name two or more candidate arms, or draw one pair read (blind_read_create, candidate)",
        )
    asked = _asked(host, scope_id, draws, criteria, reviewer)
    on = f", aspect {draws[0].aspect}" if draws[0].aspect is not None else ""
    label = name or f"blind sitting of campaign {campaign_id}{on}"
    common: set[str] | None = None
    for drawn in draws:
        probe = draw_blind_read(
            _mine(drawn),
            asked.evidence,
            asked.criteria,
            drawn.arms,
            scope_id=scope_id,
            created_by=created_by,
            seed=BLIND_READ_SEED,
        )
        held = {item.case_id for item in probe.items}
        common = held if common is None else common & held
    assert common is not None
    try:
        shares = share_cases(common, len(draws), "|".join([campaign_id, *sorted(keys), *sorted(common)]))
    except ValueError as refused:
        raise ValidationFailedError(
            f"{refused}: each case is shown once in a sitting, so each candidate needs cases of its own",
            remedy="name fewer candidates, or judge more cases on every candidate's runs",
        ) from refused
    reads = []
    for drawn, share in zip(draws, shares, strict=True):
        cases = set(share)
        read = _draw_over(
            host,
            scope_id,
            [result for result in _mine(drawn) if result.test_case_id in cases],
            asked,
            drawn.arms,
            created_by=created_by,
            name=label,
            campaign_id=campaign_id,
            planned_items=planned_items,
            reviewer=reviewer,
        )
        reads.append(read)
    for read in reads:
        host.storage.save_blind_read(read, create_only=True)
    log.info(
        "eval.blind_read_sitting_create reads=%s scope=%s by=%s cases=%d",
        ",".join(read.id for read in reads),
        scope_id,
        created_by,
        sum(len(read.items) for read in reads),
    )
    return BlindSittingDrawn(read_ids=sorted(read.id for read in reads), reads=[_line_of(host, read) for read in reads])


def blind_read_sitting(
    host: EvalHost, read_ids: Sequence[str], scope_id: str, *, rater: str | None = None
) -> BlindSittingSheet:
    """One sheet over several reads, for one person to answer in one sitting: their items interleaved so that
    answering from the top answers the first items of every read's own order, under the criteria they share.

    What it shows is what each read's own sheet shows, and no read per item. The reads are a sitting's
    (:func:`blind_read_sitting_create`): the control against each candidate, over disjoint shares of the cases, so
    one person reads every candidate in one sitting and no case comes back. Each read keeps its own planned length,
    preference and close.

    :param host: The host whose store holds the reads.
    :param read_ids: The reads sat together.
    :param scope_id: The caller's scope.
    :param rater: Whose progress to give (``answered``, ``next``), as their answers name them; None for none.
    :return: The sitting's sheet; a closed read's items are left out.
    :raises NotFoundError: A read is not stored.
    :raises ValidationFailedError: Fewer than two reads; a read named twice; criteria asked or worded differently; a
        case two reads show.
    """
    return blind_sitting(_sat(host, read_ids, scope_id), rater=rater, label_keys=False)


def blind_read_sitting_answer(
    host: EvalHost,
    read_ids: Sequence[str],
    scope_id: str,
    *,
    collected_by: str,
    person: str,
    item: str,
    verdicts: Mapping[str, str] | None = None,
    prefer: BlindPreferenceAnswer | None = None,
    skipped: bool = False,
    reason: str = "",
) -> BlindSittingProgress:
    """Record a person's answer to one item of a sitting, on the read that holds it, relayed by a caller the host
    attests for them: as :func:`blind_read_answer` records it, under this action's own name.

    It returns the person's progress through the sitting, never the read's line: the line names the read's arms, so
    after each answer it would tell which candidate that item paired with the control.

    :param host: The host whose check attests the person.
    :param read_ids: The reads sat together, as the sitting's sheet names them.
    :param scope_id: The caller's scope.
    :param collected_by: The calling identity relaying the answer, as the host resolved it.
    :param person: Whose answer it is, in the caller's spelling.
    :param item: The item answered, as the sitting's sheet names it.
    :param verdicts: As :func:`blind_read_answer`.
    :param prefer: Of a pair: the better slot, or tie.
    :param skipped: The person passed on the item; then no verdict or preference.
    :param reason: The person's own words for the answer, where given.
    :return: The person's progress through the sitting.
    :raises EvalServiceError: Status 403: the host does not attest this caller for this person; nothing is written.
    :raises NotFoundError: A read is not stored.
    :raises ConflictError: The read holding the item is closed; or other answers kept landing as this one was written.
    :raises ValidationFailedError: The reads cannot be sat together; no read of the sitting holds the item; or the
        answer is not one the item asks.
    """
    canonical = attested_person(
        host,
        scope_id=scope_id,
        collected_by=collected_by,
        person=person,
        operation=BLIND_READ_SITTING_ANSWER_ACTION,
        what="blind-read answer",
        unchecked_remedy=_UNCHECKED_REMEDY,
        refused_remedy=_REFUSED_REMEDY,
    )
    reads = _sat(host, read_ids, scope_id)
    holder = next((read for read in reads if any(each.item == item for each in read.items)), None)
    if holder is None:
        raise ValidationFailedError(
            f"no read of the sitting holds item {item!r}",
            remedy="answer an item as the sitting's sheet names it (blind_read_sitting)",
        )
    answered = _record_answer(
        host,
        holder.id,
        scope_id,
        canonical=canonical,
        collected_by=collected_by,
        item=item,
        verdicts=verdicts,
        prefer=prefer,
        skipped=skipped,
        reason=reason,
    )
    sheet = blind_sitting([answered if read.id == holder.id else read for read in reads], rater=canonical)
    return BlindSittingProgress(
        read_ids=sheet.read_ids,
        person=canonical,
        answered=len(sheet.answered),
        items=len(sheet.items),
        next=sheet.next,
    )


def _verdicts(read: BlindRead, labels: Mapping[str, str], reason: str) -> list[BlindVerdict]:
    """Each ``<slot>/<criterion>`` answer as a verdict, read on the criterion's scale as a labels file is.

    :raises ValueError: A key that is not ``<slot>/<criterion>`` of the read, or an answer its scale does not hold.
    """
    scales = {dim.name: dim.scale for dim in read.criteria}
    verdicts: list[BlindVerdict] = []
    for key, label in labels.items():
        slot, _, dim = key.partition("/")
        scale = scales.get(dim)
        if slot not in ("A", "B") or scale is None:
            raise ValueError(f"verdict {key!r} is not <slot>/<criterion> of this read's criteria ({sorted(scales)})")
        score = answer_score(str(label).strip().lower(), scale)
        if score is None:
            raise ValueError(f"verdict {key!r} answers {label!r}, which the {scale} scale of {dim!r} does not hold")
        verdicts.append(BlindVerdict(slot="A" if slot == "A" else "B", dim=dim, score=score, reason=reason))
    return verdicts


# --- a model's reading -----------------------------------------------------------------------------------------


def keep_review(
    host: EvalHost,
    read_id: str,
    scope_id: str,
    answers: Sequence[BlindAnswer],
    review: BlindReview,
    *,
    at: int | None = None,
) -> BlindRead:
    """Keep a model's answers on the read: only inside the read's own review job, and only the declared reviewer's.

    Called by the job :func:`blind_read_review` starts. The job it runs in (:func:`~threetears.evals.kernel.job_context.running_job`)
    must be the one the read recorded when the review was started; anything else is refused and nothing is written,
    so no caller can put a model's answer on a read by any other door.

    The job keeps each answer as its call returns, and its reading so far with it: the first keep adds the reading, and
    each later one writes it again in its place (``at``). An answer replaces the model's earlier one to its item, so a
    keep made twice leaves what one leaves.

    :param host: The host whose store holds the read.
    :param read_id: The read.
    :param scope_id: Its scope.
    :param answers: The model's answers, each named by the reviewer.
    :param review: The reading: its calls, cost and what went unanswered.
    :param at: Where in the read's ``reviews`` this reading stands since its first keep; None for a first keep, which
        adds it last.
    :return: The read as stored.
    :raises EvalServiceError: Status 403: not inside the read's review job, or an answer is not the declared
        reviewer's; nothing is written.
    :raises NotFoundError: No such read.
    :raises ConflictError: The read was closed while the model read it.
    """
    job = running_job()

    def apply(read: BlindRead) -> BlindRead:
        if job is None or read.review_job_id is None or job != read.review_job_id:
            log.warning(
                "eval.blind_read_review refused job=%s read=%s scope=%s: not the read's review job",
                job,
                read_id,
                scope_id,
            )
            raise EvalServiceError(
                f"blind read {read_id} takes a model's answers only from its own review job, and this is "
                f"{'no job' if job is None else f'job {job}'}",
                status_code=403,
                details={"read_id": read_id},
                remedy="have the read's declared reviewer read it (blind_read_review)",
            )
        if stray := sorted(
            {answer.rater for answer in answers if answer.made_by != "model" or answer.rater != read.reviewer}
        ):
            raise EvalServiceError(
                f"blind read {read_id} declared {read.reviewer} as its reviewer, and answers name {', '.join(stray)}",
                status_code=403,
                details={"read_id": read_id},
                remedy="have the read's declared reviewer read it (blind_read_review)",
            )
        _DOOR.refuse_closed(read, "model's answers")
        for answer in answers:
            check_answer(read, answer)
        given = {answer.item for answer in answers}
        kept = [
            each
            for each in read.answers
            if not (each.item in given and each.rater == read.reviewer and each.made_by == "model")
        ]
        reviews = [*read.reviews, review] if at is None else [*read.reviews[:at], review, *read.reviews[at + 1 :]]
        return read.model_copy(update={"answers": [*kept, *answers], "reviews": reviews})

    return _DOOR.rewrite(host, read_id, scope_id, apply)


async def blind_read_review(host: OpsHost, read_id: str, scope_id: str) -> JobsStarted:
    """Have the read's declared reviewer model answer what it has not, as a job: priced and admitted first.

    Each unanswered item is one call (:func:`~threetears.evals.run.blind_review.plan_review`), admitted together
    against the host's out-of-run cap under the purpose ``reviewer``; a cap that cannot pay refuses the call and
    nothing is spent. The job asks nothing until the read names it, and its answers are kept only from inside it
    (:func:`keep_review`), each as its call returns: a review cancelled, out of time or failed part way leaves what it
    paid for on the read, and the next review asks the rest. A job that fails to start leaves the read as it was, and
    the failure reaches the caller, so a later review can start. ``job_poll`` on the job returns the read's line once it ends.

    :param host: The host whose clients and job manager serve the review.
    :param read_id: The read.
    :param scope_id: The caller's scope.
    :return: The started job.
    :raises NotFoundError: No such read.
    :raises ConflictError: The read is closed, or its review is already running.
    :raises ValidationFailedError: The read declared no reviewer, the reviewer has answered every item, or the cap
        cannot pay for the calls.
    :raises StorageError: The job's record could not be written; nothing started, and the read is as it was.
    """
    eval_host = host.eval_host
    read, _ = await run_blocking(eval_host.blocking_executor, _DOOR.loaded, eval_host, read_id, scope_id)
    _DOOR.refuse_closed(read, "review")
    if read.reviewer is None:
        raise ValidationFailedError(
            f"blind read {read_id} declared no reviewer, and one is declared when a read is drawn, never after",
            remedy="draw a read with a reviewer (blind_read_create, reviewer)",
        )
    await _DOOR.refuse_under_way(host, read)
    answered = {answer.item for answer in read.answers if answer.made_by == "model"}
    todo = {item.item for item in read.items} - answered
    if not todo:
        raise ValidationFailedError(
            f"{read.reviewer} has answered every item of blind read {read_id}",
            remedy="close the read (blind_read_close)",
        )
    sheet = blind_sheet(read, label_keys=False)
    planned = plan_review(sheet, todo)
    budget = OutOfRunBudget(
        store=eval_host.storage,
        scope_id=scope_id,
        cap_usd=host.out_of_run_cap(),
        campaign_id=read.campaign_id,
        blocking_executor=eval_host.blocking_executor,
    )
    client = eval_host.completion_clients("a blind read's reviewer")("judge", read.reviewer)
    try:
        await refresh_prices(client)
        admitted = await run_blocking(
            eval_host.blocking_executor, budget.admit, client, REVIEWER_PURPOSE, list(planned.values())
        )
    # prawduct:ok-broad-except — not handled: a client that admitted nothing is released, and what refused is re-raised
    except BaseException:
        await client.aclose()
        raise
    calls = dict(zip(planned, admitted, strict=True))
    reviewer = read.reviewer

    async def made() -> BlindReadLine:
        at: int | None = None

        async def keep(answers: Sequence[BlindAnswer], review: BlindReview) -> BlindRead:
            nonlocal at
            # Named by the model the read declared: the client may name an alias of it, and its served model is kept.
            writing = asyncio.ensure_future(
                run_blocking(
                    eval_host.blocking_executor,
                    keep_review,
                    eval_host,
                    read_id,
                    scope_id,
                    [answer.model_copy(update={"rater": reviewer}) for answer in answers],
                    review.model_copy(update={"reviewer": reviewer}),
                    at=at,
                )
            )
            try:
                # A cancel waits for the write: one still queued for a worker would be dropped with the answer paid for.
                cancelled = await wait_through_cancellation(writing)
                kept = writing.result()
            finally:
                # It holds the write's error, which raises through this frame: let go, or the two are a cycle.
                del writing
            if cancelled:
                raise asyncio.CancelledError
            at = len(kept.reviews) - 1 if at is None else at
            return kept

        async def keep_one(answer: BlindAnswer, so_far: BlindReview) -> None:
            await keep([answer], so_far)

        try:
            _, review = await answer_sheet(sheet, client, budget, calls, reused=len(answered), keep=keep_one)
        finally:
            await client.aclose()
        # Every answer is kept; what is left to write is the reading as it ended.
        kept = await keep([], review)
        return await run_blocking(eval_host.blocking_executor, _line_of, eval_host, kept)

    label = f"{reviewer} reads blind read {read.name}"
    work = action_job_work(
        scope_id,
        action=REVIEW_ACTION,
        run=made,
        label=label,
        budget_s=DEFAULT_ACTION_JOB_BUDGET_S,
        discard=client.aclose,
    )

    return await _DOOR.start(
        host,
        read,
        AdmittedJob(work=work, kind="action", target_id=REVIEW_ACTION, label=label),
        client.aclose,
        admits=lambda current: _DOOR.refuse_closed(current, "review"),
    )


# --- close, and reading back -----------------------------------------------------------------------------------


def _unwritten(host: EvalHost, ratings: Sequence[_Rating], scope_id: str) -> list[_Rating]:
    """Those of a closed read's ``ratings`` the store does not hold: none is stored under the rating's id given at the
    same time or later (a later one is the rater's own, which stands).

    A model's rating stored before ratings named their read is under the id its result, criterion and name alone give,
    and counts as this one: a read closed then has nothing left to write."""
    stored: dict[tuple[str, str], list[_Rating]] = {}
    pending: list[_Rating] = []
    for rating in ratings:
        place = (rating.doc_type, rating.result_id)
        if place not in stored:
            query = (
                host.storage.query_calibration_ratings
                if isinstance(rating, CalibrationRating)
                else host.storage.query_unit_ratings
            )
            stored[place] = list(query(scope_id, result_id=rating.result_id))
        held = next((each for each in stored[place] if each.id == rating.id), None) or next(
            (each for each in stored[place] if _before_reads_were_named(each, rating)), None
        )
        if held is None:
            pending.append(rating)
            continue
        mine, theirs = _instant(rating.rated_at), _instant(held.rated_at)
        if mine is not None and theirs is not None:
            behind = theirs < mine
        else:
            behind = held.rated_at != rating.rated_at
        if behind:
            pending.append(rating)
    return pending


def _before_reads_were_named(stored: _Rating, rating: _Rating) -> bool:
    """Whether ``stored`` is a model's rating of what ``rating`` rates, written before a rating named its read."""
    unnamed = rating_holder(rating.rubric_dim, rating.rater, rating.rater_kind)
    return (
        rating.rater_kind == "agent"
        and stored.holder == unnamed
        and stored.confirmed_draft is None
        and (isinstance(stored, CalibrationRating) or (isinstance(rating, UnitRating) and stored.unit == rating.unit))
    )


def _named(rating: _Rating) -> str:
    """A rating as a line names one that is not stored: whose, on what criterion, of what."""
    unit = "" if isinstance(rating, CalibrationRating) else f"unit {rating.unit} of "
    return f"{rating.rater} on {rating.rubric_dim} of {unit}result {rating.result_id}"


def _write(host: EvalHost, rating: _Rating, scope_id: str) -> None:
    """Write one of a closed read's ratings through the write its kind has, which reads the result and binds it.

    :raises EvalServiceError: As :func:`~threetears.evals.run.rate_result` and
        :func:`~threetears.evals.run.ratings.rate_unit` raise it.
    """
    given: dict[str, Any] = {
        "result_id": rating.result_id,
        "scope_id": scope_id,
        "rubric_dim": rating.rubric_dim,
        "rater": rating.rater,
        "rater_kind": rating.rater_kind,
        "score": rating.score,
        "reason": rating.reason,
        "source": rating.source,
        "served_model": rating.served_model,
        "collected_by": rating.collected_by,
        "rated_at": rating.rated_at,
    }
    if isinstance(rating, CalibrationRating):
        rate_result(host.storage, **given)
    else:
        rate_unit(host.storage, unit=rating.unit, **given)


def _instant(stamp: str) -> datetime | None:
    """``stamp`` as an aware instant; None where it is not ISO-8601 with an offset (then it is compared as written)."""
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        # NOSILENT: a stamp that is not ISO-8601 is an expected input, not a fault: the caller compares it as written
        return None
    return instant if instant.tzinfo is not None else None


class _RatingsUnwritten(StorageError):
    """The store refused a closed read's rating: a store failure whose remedy names the call that finishes the close."""

    def __init__(self, message: str):
        EvalServiceError.__init__(
            self,
            message=message,
            status_code=503,
            remedy="close the read again (blind_read_close) once the store answers: it writes the ratings still missing",
        )


def blind_read_close(host: EvalHost, read_id: str, scope_id: str, *, closed_by: str) -> BlindReadLine:
    """Close the read: store what the core read, refuse every later answer, then write its answers as ratings.

    The conditional save of the closed read decides the close: an answer that lands after the read was loaded
    refuses it (ask again), and no rating is written for a read still open. Only then is each verdict written through
    :func:`~threetears.evals.run.rate_result` (of a unit, :func:`~threetears.evals.run.ratings.rate_unit`), which reads
    the result and binds the rating to what was rated: a
    person's as the person's (naming the read and the caller that relayed it), a model's as an agent's (naming the read
    and the model that served the answer, so it stands beside the ratings of any other read). A rating not
    written (its result gone, or the person's own later rating stands) is listed with why, never dropped.

    A rating write that fails (the store) reaches the caller with the read closed. Closing it again writes the ratings
    the first close did not; a closed read whose ratings are all stored, or none of whose missing ones can be written,
    refuses a second close. A read closed before any rater answered every planned item is closed early, and its
    preference is the anytime test's.

    :param host: The host whose store holds the read and its results.
    :param read_id: The read.
    :param scope_id: The caller's scope.
    :param closed_by: Who closed it.
    :return: The closed read, with what it found and the ratings written.
    :raises NotFoundError: No such read.
    :raises ConflictError: It is already closed with every rating stored; or closed, and each rating still missing
        is refused (listed with why, in the message and ``details["not_written"]``); or an answer landed while it was
        being closed (ask again).
    :raises StorageError: The store refused a rating; the read is closed, the store's failure is the cause, and the
        remedy is to close it again, which writes the ratings still missing.
    """
    read, etag = _DOOR.loaded(host, read_id, scope_id)
    ratings: list[_Rating]
    if read.closed_at is None:
        result_ids = list(dict.fromkeys(output.result_id for item in read.items for output in item.outputs))
        results = [
            result
            for result_id in result_ids
            if (result := host.storage.load_eval_result(result_id, scope_id)) is not None
        ]
        run_ids = sorted({run_id for arm in read.arms for run_id in arm.run_ids})
        judges = {
            run.judge_model for run_id in run_ids if (run := host.storage.load_eval_run(run_id, scope_id)) is not None
        }
        judge_models = {judge for judge in judges if judge is not None}
        closed = close_blind_read(read, results, judge_models=judge_models, closed_by=closed_by)
        host.storage.save_blind_read(closed.read, if_match=etag)
        stored, ratings = closed.read, [*closed.ratings, *closed.unit_ratings]
    else:
        # A close whose rating writes failed after the read was closed: what it left unwritten, from the read as stored.
        stored = read
        ratings = _unwritten(host, blind_ratings(read), scope_id)
    written = 0
    not_written: list[str] = []
    for rating in ratings:
        try:
            _write(host, rating, scope_id)
        except (NotFoundError, ConflictError, ValidationFailedError) as refused:
            not_written.append(f"{_named(rating)}: {refused}")
            continue
        except StorageError as failed:
            log.warning(
                "eval.blind_read_close ratings_unwritten read=%s scope=%s written=%d of=%d",
                read_id,
                scope_id,
                written,
                len(ratings),
                exc_info=True,
            )
            raise _RatingsUnwritten(
                f"blind read {read_id} is closed, and the store refused a rating after {written} of {len(ratings)} "
                f"were written: {failed.message}"
            ) from failed
        written += 1
    if read.closed_at is not None and not written:
        if not not_written:
            # Every rating is stored: nothing is left to close.
            _DOOR.refuse_closed(read, "second close")
        refused_all = ConflictError(
            f"blind read {read_id} is closed, and none of the {len(not_written)} rating(s) it has not written can be: "
            + "; ".join(not_written),
            remedy="nothing is left to close: each rating listed stays unwritten for the reason given",
        )
        refused_all.details["not_written"] = not_written
        raise refused_all
    log.info(
        "eval.blind_read_close read=%s scope=%s by=%s early=%s ratings=%d not_written=%d resumed=%s",
        read_id,
        scope_id,
        closed_by,
        stored.closed_early,
        written,
        len(not_written),
        read.closed_at is not None,
    )
    return _line_of(host, stored, ratings_written=written, ratings_not_written=not_written)


def blind_read_get(host: EvalHost, read_id: str, scope_id: str) -> BlindReadLine:
    """One read's line: what was drawn, who has answered how far, and once closed what it found, and which of its
    ratings the store holds: a close whose rating writes failed left some out, and closing again writes them.

    :param host: The host whose store holds the read.
    :param read_id: The read.
    :param scope_id: The caller's scope.
    :return: Its line.
    :raises NotFoundError: No such read.
    """
    read, _ = _DOOR.loaded(host, read_id, scope_id)
    if read.closed_at is None:
        return _line_of(host, read)
    ratings = blind_ratings(read)
    missing = _unwritten(host, ratings, scope_id)
    return _line_of(
        host,
        read,
        ratings_stored=len(ratings) - len(missing),
        ratings_missing=[_named(rating) for rating in missing],
    )


def blind_reads_list(
    host: EvalHost,
    scope_id: str,
    *,
    campaign_id: str | None = None,
    cursor: str | None = None,
    limit: int = LIST_PAGE_SIZE,
) -> BlindReadListing:
    """One page of the scope's blind reads, oldest first, optionally of those drawn over one campaign, and the next
    page's cursor.

    :param host: The host whose store holds them.
    :param scope_id: The caller's scope.
    :param campaign_id: Only the reads over this campaign; None for every read. The cursor is bound to it.
    :param cursor: The ``next`` of the page before; None reads the first page.
    :param limit: The reads a page holds, 1 to :data:`~threetears.evals.kernel.list_pages.LIST_PAGE_MAX`.
    :return: The page: each read's line.
    :raises ValidationFailedError: ``cursor`` is not one ``blind_reads_list`` returned under this filter, or ``limit``
        is out of range.
    """
    filters = {"campaign_id": campaign_id}
    page, after = host.storage.query_blind_reads_page(
        scope_id,
        limit=check_page_limit(limit),
        after=None if cursor is None else decode_list_cursor("blind_reads_list", filters, cursor),
        campaign_id=campaign_id,
    )
    # Reads stored before a read kept its own count are counted over the scope, read once for the page that holds any.
    uncounted = any(read.earlier_reads is None for read in page)
    every = host.storage.query_blind_reads(scope_id) if uncounted else []
    return BlindReadListing(
        reads=[
            _line(read, _DOOR.earlier(every, read) if read.earlier_reads is None else read.earlier_reads)
            for read in page
        ],
        next=None if after is None else encode_list_cursor("blind_reads_list", filters, *after),
    )


__all__ = [
    "BLIND_READ_ANSWER_ACTION",
    "BLIND_READ_SITTING_ANSWER_ACTION",
    "BlindReadLine",
    "BlindReadListing",
    "BlindSittingDrawn",
    "BlindSittingProgress",
    "blind_read_answer",
    "blind_read_close",
    "blind_read_create",
    "blind_read_get",
    "blind_read_review",
    "blind_read_sheet",
    "blind_read_sitting",
    "blind_read_sitting_answer",
    "blind_read_sitting_create",
    "blind_reads_list",
]
