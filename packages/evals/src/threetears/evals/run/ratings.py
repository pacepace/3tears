"""Calibration ratings — the write a rater makes when they score a result the judge already scored.

A rating says whether a person or an agent wrote it (``rater_kind``): only a person's calibrates the judge
against people, so an agent's — a model rating through a tool — is kept out of that agreement and listed.

A judge's agreement with people is only as good as the ratings it is read against, so the write
takes from the caller only what a person decides — who they are, which dimension, the score and
why — and reads everything else off the stored result: its run, the dimension's scale, and whether
the judge scored that dimension at all. A rating of a dimension the judge did not score has
nothing to be compared with, and a scale the caller asserted could disagree with the score it is
compared to; both are refused here rather than surfacing later as an unpaired rating.

Read back through ``AnalysisContextBundle.judge_agreement``, which pairs each rating with the result's judge score at
read time. A rater who rates the same dimension of the same result again, as the same kind of rater,
replaces their earlier rating: the document's id is derived from the result, the dimension, the rater
and the rater's kind — so an agent rating under a person's identity stands beside that person's rating
rather than overwriting it.

**A rating is also bound to what the rater read** (#628). The judge stamps each score with its label key —
the fingerprint of the evidence it read and of the dimension's definition — and the write copies that key onto
the rating, from the stored score rather than from the caller. So the label pairs with every judge score of a
byte-identical output on the same criterion, on any result, and a frozen judge case finds it by the key. A
score made outside a judge phase has none, and its rating is read by its result alone.

**A rating carries what was rated** (durable v15.1). Ratings are durable: a core baseline reset deletes the run,
result and trace a rating was given on, and the rating stays. So the write copies the content the rater read onto
the rating (:class:`~threetears.evals.schema.RatedOutput`): the criterion, the scenario and the evidence, rebuilt
from what the run recorded under the one check a judge freeze rebuilds a case under
(:func:`~threetears.evals.run.rejudge.reproducible_judge_inputs`), and proven against the score's label key. When
that check refuses (the template was edited after the run, the run is still being written, the trace stored no
evidence, the score carries no label key), the person's judgment is still recorded: the rating is written with
``rated_withheld`` set to the refusal, and a warning is logged naming it. It is a label that cannot outlive its
evidence, and every reader that rebuilds cases from labels names it.

**A person's rating relayed for them names who relayed it** (durable v16.1): ``collected_by``, the caller the host
attested for that person, and ``source``, where the person gave it. An agent relaying a person's blind-read verdicts
records them as the person's through :func:`~threetears.evals.ops.result_rate_person`, which asks the host
(``EvalHost.attests_person``) before it writes; the engine never decides on its own that a rating is a person's.

**A person-confirmed model draft is its own kind of label** (durable v17.11): a model drafted it, a person confirmed
it, and the draft anchored what the person gave. It is written as an agent's rating under the confirming person's name,
carrying :class:`~threetears.evals.schema.ConfirmedDraft`, so every read that counts a person's labels reads it apart
(``CalibrationRating.labelled_by`` names it ``confirmed_draft``). An agent's own rating under that name never replaces
it: the person's confirmation is not regenerable.

**Deleting a result does not delete its ratings.** They stay, and every agreement read lists them as
``result_unresolved`` — a person's judgement is not regenerable, and a rating that silently
disappeared would shrink a dimension's n with nothing saying why.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from pydantic import ValidationError

from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.kernel.storage import UnreadableRecordError
from threetears.evals.run.rejudge import JudgeInputStore, reproducible_judge_inputs
from threetears.evals.schema.models import (
    RESERVED_DIM_IDS,
    CalibrationRating,
    ConfirmedDraft,
    EvalResult,
    EvalRun,
    RatedOutput,
    RaterKind,
    RubricScore,
    label_key_of,
    utc_now_iso,
)
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.kernel.remedies import FIND_RESULT, SCHEMA_REMEDY

log = get_logger(__name__)


class RatingStore(JudgeInputStore, Protocol):
    """The calls a rating makes: read the rated result, its run and what its judge read, and write the rating.

    The reads :func:`~threetears.evals.run.rejudge.reproducible_judge_inputs` makes, which rebuild the rated content,
    plus the result, its run and the write. Structural, so :class:`~threetears.evals.kernel.storage.EvalStorage`
    satisfies it by having the methods. Positional parameters are positional-only.
    """

    def load_eval_result(self, result_id: str, scope_id: str, /) -> EvalResult | None:
        """Load one result within a scope, or ``None``."""
        ...

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        """Load one run within a scope, or ``None``."""
        ...

    def save_calibration_rating(self, rating: CalibrationRating, /) -> None:
        """Write a rating; raises ``StorageError`` on failure rather than returning a flag."""
        ...

    def query_calibration_ratings(self, scope_id: str, /, *, result_id: str | None = None) -> list[CalibrationRating]:
        """The ratings in a scope, narrowed to one result's: read for the rating a dated write would replace."""
        ...


def rate_result(
    storage: RatingStore,
    *,
    result_id: str,
    scope_id: str,
    rubric_dim: str,
    rater: str,
    rater_kind: RaterKind,
    score: int,
    reason: str,
    source: str | None = None,
    collected_by: str | None = None,
    rated_at: str | None = None,
    confirmed_draft: ConfirmedDraft | None = None,
) -> CalibrationRating:
    """Record one rater's score for one judged dimension of one result — a person's, or an agent's.

    :param storage: Where the result is read and the rating written.
    :param result_id: The result rated.
    :param scope_id: The scope it lives in.
    :param rubric_dim: The judged dimension, spelled as the result's score spells it (a template
        dimension's ``<context>.<dim>``, or a reserved dual-score axis id).
    :param rater: Who rated, as the host names them: a person's account, or an agent's identity.
    :param rater_kind: ``person`` or ``agent``. Required, and the caller's to state from what it knows of who is
        calling — an agent writing through a tool is an ``agent`` whatever account it acts for — because only
        a person's rating is read as judge-versus-human agreement.
    :param score: The score, on the dimension's scale: 1-5, or 1 (pass) / 0 (fail).
    :param reason: The rater's own words for the score.
    :param source: Where the person gave the rating, when someone else relays it for them (a blind read's id);
        ``None`` for a rating its rater, or the host for its person, records directly. Set with ``collected_by``.
    :param collected_by: Who relayed the person's rating: the caller the host attested for that person. The caller
        vouches here, not this function: a host's own code is the host, and an action caller reaches this only through
        :func:`~threetears.evals.ops.result_rate_person`, which asks the host first. Set with ``source``.
    :param rated_at: When the rater gave the rating, ISO-8601 with an offset and no later than now; stored in UTC.
        ``None`` is now. A relay names the person's own time, because a dated write decides which of the rater's
        ratings stands (below).
    :param confirmed_draft: Set when the rating is a model's drafted label the person named in ``rater`` confirmed:
        the drafting model, and who relayed the confirmation and where. Only on an agent's rating (``rater_kind``
        ``agent``), which it stays, so it is never counted as a person's. The caller vouches for the person, as for
        ``collected_by``.
    :return: The rating as written, carrying the judge score's label key (the fingerprints of the output read
        and of the criterion) when the score has one, and what was rated (``rated``) or why it could not be
        rebuilt (``rated_withheld``). A rater holds one rating of one dimension of one result, of one kind. An
        undated write replaces the stored one. A dated write replaces a stored rating given at the same time or
        earlier, and is refused when the stored one was given later, which then stands unchanged.
    :raises ConflictError: ``rated_at`` is named, and the rater's stored rating of the same dimension of the same
        result was given later; the refusal names its time and source, and nothing is written. Or an agent's own
        rating would replace a confirmed draft stored under the same name.
    :raises NotFoundError: No such result in the scope.
    :raises ValidationFailedError: The judge scored no such dimension on the result; or the score is
        not on its scale, the dimension name is not namespaced, the rater or reason is blank, ``rater_kind``
        is neither ``person`` nor ``agent``, or ``source`` and ``collected_by`` are not both set on a person's rating
        or both ``None``, or ``rated_at`` is not an ISO-8601 time with an offset at or before now, or
        ``confirmed_draft`` is set on a person's rating.
    :raises StorageError: The write failed.
    """
    result = storage.load_eval_result(result_id, scope_id)
    if result is None:
        raise NotFoundError("result", result_id, remedy=FIND_RESULT)
    judged = result.judge_score(rubric_dim)
    if judged is None:
        scored = sorted(
            score.dim
            for score in (*result.rubric_scores, result.transcript_score, result.outcome_score)
            if score is not None
        )
        raise ValidationFailedError(
            f"result {result_id!r} carries no judge score on {rubric_dim!r}, so a rating of it has nothing to be "
            "calibrated against",
            details={"result_id": result_id, "rubric_dim": rubric_dim, "judged_dimensions": scored},
            remedy=f"rate a dimension the result was judged on: {scored or 'it was judged on none'}",
        )
    if rater_kind == "agent" and confirmed_draft is None:
        _refuse_replacing_a_confirmed_draft(storage, result, rubric_dim, rater)
    rated = _rated_content(storage, result, judged)
    if rated_at is None:
        given_at = utc_now_iso()
    else:
        given_at = _rated_at(rated_at)
        _refuse_an_older_than_the_stored(storage, result, rubric_dim, rater, rater_kind, given_at)
    try:
        rating = CalibrationRating(
            scope_id=result.scope_id,
            run_id=result.eval_run_id,
            result_id=result.id,
            rubric_dim=rubric_dim,
            rater=rater,
            rater_kind=rater_kind,
            scale=judged.scale,
            score=score,
            reason=reason,
            source=source,
            collected_by=collected_by,
            rated_at=given_at,
            # What the rater read, as the judge stamped it: the label then holds for every judgement of a
            # byte-identical output on the same criterion, not only this result's (#628).
            output_fingerprint=judged.output_fingerprint,
            criterion_fingerprint=judged.criterion_fingerprint,
            rated=rated if isinstance(rated, RatedOutput) else None,
            rated_withheld=rated if isinstance(rated, str) else None,
            confirmed_draft=confirmed_draft,
        )
    except ValidationError as e:
        raise ValidationFailedError(
            f"rating of {rubric_dim!r} on result {result_id!r} refused: {e}", remedy=SCHEMA_REMEDY
        ) from e
    storage.save_calibration_rating(rating)
    if rating.rated_withheld is not None:
        log.warning(
            "eval.rate_result rating=%s result=%s dim=%s is stored without what was rated, so it cannot outlive its "
            "evidence: %s",
            rating.id,
            result.id,
            rubric_dim,
            rating.rated_withheld,
        )
    log.info(
        "eval.rate_result result=%s run=%s scope=%s dim=%s rater=%s rater_kind=%s labelled_by=%s score=%s "
        "collected_by=%s",
        result.id,
        result.eval_run_id,
        result.scope_id,
        rubric_dim,
        rater,
        rater_kind,
        rating.labelled_by,
        score,
        collected_by if confirmed_draft is None else confirmed_draft.collected_by,
    )
    return rating


def _refuse_replacing_a_confirmed_draft(storage: RatingStore, result: EvalResult, rubric_dim: str, rater: str) -> None:
    """Refuse an agent's own rating that would replace a confirmed draft stored under the same name.

    The two share a rating's id (an agent's rating of one dimension of one result, under one name), and the stored
    one records a person's confirmation, which an agent's opinion does not stand in for.

    :raises ConflictError: Such a confirmed draft is stored; nothing is written.
    """
    stored = next(
        (
            rating
            for rating in storage.query_calibration_ratings(result.scope_id, result_id=result.id)
            if (rating.rubric_dim, rating.rater, rating.rater_kind) == (rubric_dim, rater, "agent")
        ),
        None,
    )
    if stored is None or stored.confirmed_draft is None:
        return
    raise ConflictError(
        f"{rater}'s stored rating of {rubric_dim!r} on result {result.id!r} is a draft by "
        f"{stored.confirmed_draft.drafted_by} that {rater} confirmed, so an agent's own rating under that name does "
        "not replace it",
        remedy="rate under the agent's own identity, or have the person rate it again",
    )


def _refuse_an_older_than_the_stored(
    storage: RatingStore, result: EvalResult, rubric_dim: str, rater: str, rater_kind: RaterKind, given_at: str
) -> None:
    """Refuse a dated rating given before the one the same rater already holds of the same thing, which stands.

    A person's newer opinion is not regenerable; a relay of an older one (a blind read backfilled after the person
    rated directly) would otherwise erase it under the shared id. Asked only of a write that names when it was given:
    an undated write is the rater's word now, and replaces whatever a clock elsewhere stamped. A stored time that is
    not an aware ISO-8601 instant (written by a host's own code) cannot be ordered: it is recorded, and does not block.

    :raises ConflictError: The stored rating was given later than ``given_at``, named with its time and source.
    """
    stored = next(
        (
            rating
            for rating in storage.query_calibration_ratings(result.scope_id, result_id=result.id)
            if (rating.rubric_dim, rating.rater, rating.rater_kind) == (rubric_dim, rater, rater_kind)
        ),
        None,
    )
    if stored is None:
        return
    try:
        stored_at = datetime.fromisoformat(stored.rated_at)
        if stored_at.tzinfo is None:
            raise ValueError(f"{stored.rated_at!r} names no offset")
    except ValueError as unordered:
        contain(
            unordered,
            log=log,
            what=(
                f"eval.rate_result rating={stored.id} stored rated_at {stored.rated_at!r} is not an aware ISO-8601 "
                "instant, so whether it was given after this write cannot be told; the write replaces it"
            ),
            extra={"rating_id": stored.id, "rated_at": stored.rated_at},
        )
        return
    if stored_at <= datetime.fromisoformat(given_at):
        return
    source = stored.source if stored.source is not None else "none: recorded directly"
    raise ConflictError(
        f"{rater}'s stored rating of {rubric_dim!r} on result {result.id!r} was given at {stored.rated_at} (source "
        f"{source}), later than this one's {given_at}, so it stands and this one is not written",
        remedy=f"relay only a rating {rater} gave after {stored.rated_at}; their newer rating is the one that stands",
    )


def _rated_at(stamp: str) -> str:
    """``stamp`` in UTC, as every rating's time is written, so ratings order by when they were given.

    No lower bound: a witnessed result's ``scored_at`` is when the host recorded it, which can follow a person's
    reading of the reply it records.

    :param stamp: When the rater says they rated.
    :raises ValidationFailedError: It is not ISO-8601 with an offset, or it is after now.
    """
    try:
        instant = datetime.fromisoformat(stamp)
    except ValueError:
        instant = None
    if instant is None or instant.tzinfo is None:
        raise ValidationFailedError(
            f"rated_at {stamp!r} is not an ISO-8601 time with an offset",
            remedy="give when the rater rated as e.g. 2026-10-17T14:30:00+00:00, or omit it for now",
        )
    if instant > datetime.now(UTC):
        raise ValidationFailedError(
            f"rated_at {stamp!r} is later than now", remedy="give when the rater rated, which has happened"
        )
    return instant.astimezone(UTC).isoformat()


def _rated_content(storage: RatingStore, result: EvalResult, judged: RubricScore) -> RatedOutput | str:
    """What the rater read on ``judged``, rebuilt from what the result's run recorded, or why it cannot be.

    :param storage: Where the run, template, test case and trace are read.
    :param result: The rated result.
    :param judged: Its judge score on the rated dimension.
    :return: The content, its fingerprints the score's label key; or the reason it is withheld, in words a reader of the
        rating is shown.
    :raises StorageError: A read failed: that is not a reason to withhold, and is raised as every read raises it.
    """
    if judged.output_fingerprint is None or judged.criterion_fingerprint is None:
        return (
            f"the judge score on {judged.dim!r} carries no label key (a score made outside a judge phase), so nothing "
            "proves which output and criterion the rater read"
        )
    try:
        run = storage.load_eval_run(result.eval_run_id, result.scope_id)
        if run is None:
            return f"the result's run {result.eval_run_id!r} does not load, so what its judge read cannot be rebuilt"
        inputs = reproducible_judge_inputs(
            storage, result, run, result.scope_id, request_settings="as_recorded", config_dims=()
        )
    except (NotFoundError, ValidationFailedError, UnreadableRecordError) as refused:
        return f"what the judge read cannot be rebuilt from the run: {refused}"
    criterion = next((dim for dim in inputs.template.rubric if dim.name == judged.dim), None)
    if criterion is None and judged.dim not in RESERVED_DIM_IDS:
        return f"the run's template no longer words {judged.dim!r}, so the criterion the rater read cannot be rebuilt"
    rated = RatedOutput(
        dim=judged.dim,
        scale=judged.scale,
        criterion=criterion,
        intent=inputs.template.intent,
        variation=dict(inputs.test_case.variation_params),
        goal_outcomes=list(result.goal_state_outcomes),
        judged_artifact=inputs.judged_artifact,
        evidence=inputs.judge_evidence,
    )
    rebuilt = label_key_of(rated.evidence, criterion if criterion is not None else judged.dim)
    if rebuilt != (judged.output_fingerprint, judged.criterion_fingerprint):
        return (
            "the evidence and criterion rebuilt from the run are not the ones the judge's score was stamped with (its "
            "label key differs), so they are not what the rater read"
        )
    return rated


__all__ = ["RatingStore", "rate_result"]
