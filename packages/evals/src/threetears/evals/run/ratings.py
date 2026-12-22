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
rather than overwriting it. A model's rating given on a blind read names the read and the model that served the answer,
and its id takes both: a later read of the same outputs replaces none of an earlier one's, whichever model its alias is
served by then.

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

**A unit's rating is the same write** (:func:`rate_unit`, #1566). A unit dimension's judge scores each unit of a
result, and a person's label of one is a :class:`~threetears.evals.schema.UnitRating`, a document type of its own: it
takes the unit's score, label key and evidence where a result's rating takes the dimension's, and every rule above
holds of it. No read of calibration ratings returns one.

**Deleting a result does not delete its ratings.** They stay, and every agreement read lists them as
``result_unresolved`` — a person's judgement is not regenerable, and a rating that silently
disappeared would shrink a dimension's n with nothing saying why.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.kernel.storage import UnreadableRecordError
from threetears.evals.kernel.unit_rubric import cut_units, unit_judge_evidence, unit_score
from threetears.evals.run.rejudge import JudgeInputStore, reproducible_judge_inputs
from threetears.evals.schema.models import (
    RESERVED_DIM_IDS,
    CalibrationRating,
    ConfirmedDraft,
    EvalResult,
    EvalRun,
    JudgedArtifact,
    RatedOutput,
    RaterKind,
    RubricScore,
    UnitRating,
    label_key_of,
    rating_holder,
    utc_now_iso,
)
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.kernel.remedies import FIND_RESULT, SCHEMA_REMEDY

log = get_logger(__name__)


#: Either rating a person or an agent writes: of a result's dimension, or of one unit of it.
type _Rating = CalibrationRating | UnitRating


class _RatedResultStore(JudgeInputStore, Protocol):
    """What either rating reads: the rated result, its run and what its judge read.

    The reads :func:`~threetears.evals.run.rejudge.reproducible_judge_inputs` makes, which rebuild the rated content,
    plus the result and its run. Structural, so :class:`~threetears.evals.kernel.storage.EvalStorage` satisfies it by
    having the methods. Positional parameters are positional-only.
    """

    def load_eval_result(self, result_id: str, scope_id: str, /) -> EvalResult | None:
        """Load one result within a scope, or ``None``."""
        ...

    def load_eval_run(self, run_id: str, scope_id: str, /) -> EvalRun | None:
        """Load one run within a scope, or ``None``."""
        ...


class RatingStore(_RatedResultStore, Protocol):
    """The calls a rating of a result makes: its reads (:class:`_RatedResultStore`), and the write."""

    def save_calibration_rating(self, rating: CalibrationRating, /) -> None:
        """Write a rating; raises ``StorageError`` on failure rather than returning a flag."""
        ...

    def query_calibration_ratings(self, scope_id: str, /, *, result_id: str | None = None) -> list[CalibrationRating]:
        """The ratings in a scope, narrowed to one result's: read for the rating a dated write would replace."""
        ...


class _UnitRatingStore(_RatedResultStore, Protocol):
    """The calls a rating of one unit makes: its reads (:class:`_RatedResultStore`), and the write."""

    def save_unit_rating(self, rating: UnitRating, /) -> None:
        """Write a unit's rating; raises ``StorageError`` on failure rather than returning a flag."""
        ...

    def query_unit_ratings(self, scope_id: str, /, *, result_id: str | None = None) -> list[UnitRating]:
        """The unit ratings in a scope, narrowed to one result's: read for the rating a write would replace."""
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
    served_model: str | None = None,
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
    :param source: Where the person gave the rating, when someone else relays it for them (a blind read's id), set with
        ``collected_by``; or, on an agent's rating, the blind read its model answered (``blind_read:<id>``). ``None`` for
        a rating its rater, or the host for its person, records directly.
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
    :param served_model: The model that served an agent's answer on the blind read ``source`` names, as the provider
        named it; ``None`` elsewhere, and where the read recorded none.
    :return: The rating as written, carrying the judge score's label key (the fingerprints of the output read
        and of the criterion) when the score has one, and what was rated (``rated``) or why it could not be
        rebuilt (``rated_withheld``). A rater holds one rating of one dimension of one result, of one kind, and a
        model's given on a blind read is one per read and served model (:func:`~threetears.evals.schema.models.rating_holder`). An
        undated write replaces the stored one. A dated write replaces a stored rating given at the same time or
        earlier, and is refused when the stored one was given later, which then stands unchanged.
    :raises ConflictError: ``rated_at`` is named, and the rater's stored rating of the same dimension of the same
        result was given later; the refusal names its time and source, and nothing is written. Or an agent's own
        rating would replace a confirmed draft stored under the same name.
    :raises NotFoundError: No such result in the scope.
    :raises ValidationFailedError: The judge scored no such dimension on the result; or the score is
        not on its scale, the dimension name is not namespaced, the rater or reason is blank, ``rater_kind``
        is neither ``person`` nor ``agent``, or ``source`` and ``collected_by`` are not both set on a person's rating
        or both ``None``, or ``collected_by`` is set on an agent's, or ``served_model`` on any but an agent's that names
        its ``source``, or ``rated_at`` is not an ISO-8601 time with an offset at or before now, or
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
    what = f"{rubric_dim!r} on result {result.id!r}"
    given_at = _given_at(
        storage.query_calibration_ratings(result.scope_id, result_id=result.id)
        if _replaces_a_checked_rating(rater_kind, confirmed_draft, rated_at)
        else (),
        rating_holder(rubric_dim, rater, rater_kind, source=source, served_model=served_model),
        rater,
        rater_kind,
        what,
        rated_at=rated_at,
        confirmed_draft=confirmed_draft,
    )
    try:
        rating = CalibrationRating(
            **_rating_fields(
                result,
                judged,
                _rated_content(storage, result, judged),
                rater=rater,
                rater_kind=rater_kind,
                score=score,
                reason=reason,
                source=source,
                collected_by=collected_by,
                rated_at=given_at,
                confirmed_draft=confirmed_draft,
                served_model=served_model,
            )
        )
    except ValidationError as e:
        raise ValidationFailedError(f"rating of {what} refused: {e}", remedy=SCHEMA_REMEDY) from e
    storage.save_calibration_rating(rating)
    _log_rated(rating)
    return rating


def rate_unit(
    storage: _UnitRatingStore,
    *,
    result_id: str,
    scope_id: str,
    rubric_dim: str,
    unit: int,
    rater: str,
    rater_kind: RaterKind,
    score: int,
    reason: str,
    source: str | None = None,
    collected_by: str | None = None,
    rated_at: str | None = None,
    confirmed_draft: ConfirmedDraft | None = None,
    served_model: str | None = None,
) -> UnitRating:
    """Record one rater's score for a unit dimension's verdict on one unit of one result.

    :func:`rate_result` for one unit, by its rules: only a person's calibrates the judge, a relayed one names its relay,
    a dated write never replaces a later one, and an agent's own rating never replaces a confirmed draft.

    :param storage: Where the result is read and the rating written.
    :param result_id: The result rated.
    :param scope_id: The scope it lives in.
    :param rubric_dim: The unit dimension, as the template's ``unit_rubric`` names it.
    :param unit: The unit, by its index in the result's cut.
    :param rater: As :func:`rate_result`.
    :param rater_kind: As :func:`rate_result`.
    :param score: 1 (pass) or 0 (fail).
    :param reason: The rater's own words for the score.
    :param source: As :func:`rate_result`.
    :param collected_by: As :func:`rate_result`.
    :param rated_at: As :func:`rate_result`.
    :param confirmed_draft: As :func:`rate_result`.
    :param served_model: As :func:`rate_result`.
    :return: The rating as written, bound to the label key of the judge's score of that unit, and carrying what the
        judge read of it (``rated``) or why that could not be rebuilt (``rated_withheld``).
    :raises ConflictError: As :func:`rate_result`, over the rater's stored rating of the same unit.
    :raises NotFoundError: No such result in the scope.
    :raises ValidationFailedError: The judge scored no such unit on the dimension, or its score carries no label key; or
        as :func:`rate_result`.
    :raises StorageError: The write failed.
    """
    result = storage.load_eval_result(result_id, scope_id)
    if result is None:
        raise NotFoundError("result", result_id, remedy=FIND_RESULT)
    judged = unit_score(result.unit_scores, rubric_dim, unit)
    if judged is None or judged.label_key is None:
        scored = {dim: [each.unit for each in held.units if each.score] for dim, held in result.unit_scores.items()}
        raise ValidationFailedError(
            f"result {result_id!r} carries no judge score bound to what was read on unit {unit} of {rubric_dim!r}, so "
            "a rating of it has nothing to be calibrated against",
            details={"result_id": result_id, "rubric_dim": rubric_dim, "unit": unit, "judged_units": scored},
            remedy=f"rate a unit the result's judge scored: {scored or 'it was judged on none'}",
        )
    what = f"{rubric_dim!r} on unit {unit} of result {result.id!r}"
    given_at = _given_at(
        [each for each in storage.query_unit_ratings(result.scope_id, result_id=result.id) if each.unit == unit]
        if _replaces_a_checked_rating(rater_kind, confirmed_draft, rated_at)
        else (),
        rating_holder(rubric_dim, rater, rater_kind, source=source, served_model=served_model),
        rater,
        rater_kind,
        what,
        rated_at=rated_at,
        confirmed_draft=confirmed_draft,
    )
    try:
        rating = UnitRating(
            unit=unit,
            **_rating_fields(
                result,
                judged,
                _rated_content(storage, result, judged, unit=unit),
                rater=rater,
                rater_kind=rater_kind,
                score=score,
                reason=reason,
                source=source,
                collected_by=collected_by,
                rated_at=given_at,
                confirmed_draft=confirmed_draft,
                served_model=served_model,
            ),
        )
    except ValidationError as e:
        raise ValidationFailedError(f"rating of {what} refused: {e}", remedy=SCHEMA_REMEDY) from e
    storage.save_unit_rating(rating)
    _log_rated(rating)
    return rating


def _rating_fields(
    result: EvalResult, judged: RubricScore, rated: RatedOutput | str, *, score: int, **given: Any
) -> dict[str, Any]:
    """The fields either rating is built from: what the result and its judge's score decide, and what the rater gave.

    :param result: The rated result.
    :param judged: The judge's score rated, of the result's dimension or of one unit.
    :param rated: What the rater read, or why it is withheld (:func:`_rated_content`).
    :param score: The rater's score.
    :param given: The rater's other fields, as the rating names them.
    :return: The fields.
    """
    return {
        "scope_id": result.scope_id,
        "run_id": result.eval_run_id,
        "result_id": result.id,
        "rubric_dim": judged.dim,
        "scale": judged.scale,
        "score": score,
        # What the rater read, as the judge stamped it: the label then holds for every judgement of a
        # byte-identical output on the same criterion, not only this result's (#628).
        "output_fingerprint": judged.output_fingerprint,
        "criterion_fingerprint": judged.criterion_fingerprint,
        "rated": rated if isinstance(rated, RatedOutput) else None,
        "rated_withheld": rated if isinstance(rated, str) else None,
        **given,
    }


def _log_rated(rating: _Rating) -> None:
    """Log a rating written, and, as a warning, one stored without what was rated."""
    place = rating.rubric_dim if isinstance(rating, CalibrationRating) else f"{rating.rubric_dim}[unit {rating.unit}]"
    if rating.rated_withheld is not None:
        log.warning(
            "eval.rate_result rating=%s result=%s dim=%s is stored without what was rated, so it cannot outlive its "
            "evidence: %s",
            rating.id,
            rating.result_id,
            place,
            rating.rated_withheld,
        )
    log.info(
        "eval.rate_result result=%s run=%s scope=%s dim=%s rater=%s rater_kind=%s labelled_by=%s score=%s "
        "collected_by=%s",
        rating.result_id,
        rating.run_id,
        rating.scope_id,
        place,
        rating.rater,
        rating.rater_kind,
        rating.labelled_by,
        rating.score,
        rating.collected_by if rating.confirmed_draft is None else rating.confirmed_draft.collected_by,
    )


def _replaces_a_checked_rating(
    rater_kind: RaterKind, confirmed_draft: ConfirmedDraft | None, rated_at: str | None
) -> bool:
    """Whether the stored rating a write would replace decides if it may: an agent's own rating, which replaces no
    confirmed draft, or a dated one, which replaces no later one. Any other write replaces whatever stands."""
    return rated_at is not None or (rater_kind == "agent" and confirmed_draft is None)


def _given_at(
    stored: Iterable[_Rating],
    holder: tuple[str, ...],
    rater: str,
    rater_kind: RaterKind,
    what: str,
    *,
    rated_at: str | None,
    confirmed_draft: ConfirmedDraft | None,
) -> str:
    """When a rating is given, once the one it would replace is known to admit it.

    :param stored: The stored ratings of the thing rated.
    :param holder: Whose rating the write is (:func:`~threetears.evals.schema.models.rating_holder`), which names the
        one it would replace.
    :param rater: Who rated.
    :param rater_kind: As what.
    :param what: What is rated, as a refusal says it.
    :param rated_at: When the rater says they rated; None for now.
    :param confirmed_draft: The write's confirmed draft, if it is one.
    :return: The time, in UTC.
    :raises ConflictError: The stored rating stands (:func:`_refuse_replacing_a_confirmed_draft`,
        :func:`_refuse_an_older_than_the_stored`); nothing is written.
    :raises ValidationFailedError: ``rated_at`` is no time a rating can be given at.
    """
    held = next((each for each in stored if each.holder == holder), None)
    if rater_kind == "agent" and confirmed_draft is None:
        _refuse_replacing_a_confirmed_draft(held, what, rater)
    if rated_at is None:
        return utc_now_iso()
    given_at = _rated_at(rated_at)
    _refuse_an_older_than_the_stored(held, what, rater, given_at)
    return given_at


def _refuse_replacing_a_confirmed_draft(stored: _Rating | None, what: str, rater: str) -> None:
    """Refuse an agent's own rating that would replace a confirmed draft stored under the same name.

    The two share a rating's id (an agent's rating of one thing, under one name), and the stored
    one records a person's confirmation, which an agent's opinion does not stand in for.

    :raises ConflictError: Such a confirmed draft is stored; nothing is written.
    """
    if stored is None or stored.confirmed_draft is None:
        return
    raise ConflictError(
        f"{rater}'s stored rating of {what} is a draft by "
        f"{stored.confirmed_draft.drafted_by} that {rater} confirmed, so an agent's own rating under that name does "
        "not replace it",
        remedy="rate under the agent's own identity, or have the person rate it again",
    )


def _refuse_an_older_than_the_stored(stored: _Rating | None, what: str, rater: str, given_at: str) -> None:
    """Refuse a dated rating given before the one the same rater already holds of the same thing, which stands.

    A person's newer opinion is not regenerable; a relay of an older one (a blind read backfilled after the person
    rated directly) would otherwise erase it under the shared id. Asked only of a write that names when it was given:
    an undated write is the rater's word now, and replaces whatever a clock elsewhere stamped. A stored time that is
    not an aware ISO-8601 instant (written by a host's own code) cannot be ordered: it is recorded, and does not block.

    :raises ConflictError: The stored rating was given later than ``given_at``, named with its time and source.
    """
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
        f"{rater}'s stored rating of {what} was given at {stored.rated_at} (source "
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


def _rated_content(
    storage: _RatedResultStore, result: EvalResult, judged: RubricScore, *, unit: int | None = None
) -> RatedOutput | str:
    """What the rater read on ``judged``, rebuilt from what the result's run recorded, or why it cannot be.

    :param storage: Where the run, template, test case and trace are read.
    :param result: The rated result.
    :param judged: Its judge score on the rated dimension, or on the rated unit of it.
    :param unit: The unit ``judged`` is of, whose text the rater read (:func:`unit_judge_evidence`), worded as a
        document as its judge was asked; None for a score of the whole output.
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
    evidence, judged_artifact = inputs.judge_evidence, inputs.judged_artifact
    if unit is not None:
        if inputs.claim_evidence is None or unit not in cut_units(inputs.claim_evidence):
            return f"the result's trace stores no unit {unit}, so what the judge read of it cannot be rebuilt"
        evidence = unit_judge_evidence(evidence, inputs.claim_evidence, unit)
        judged_artifact = JudgedArtifact.DOCUMENT
    asked = inputs.template.rubric if unit is None else inputs.template.unit_rubric
    criterion = next((dim for dim in asked if dim.name == judged.dim), None)
    if criterion is None and judged.dim not in RESERVED_DIM_IDS:
        return f"the run's template no longer words {judged.dim!r}, so the criterion the rater read cannot be rebuilt"
    rated = RatedOutput(
        dim=judged.dim,
        scale=judged.scale,
        criterion=criterion,
        intent=inputs.template.intent,
        variation=dict(inputs.test_case.variation_params),
        goal_outcomes=list(result.goal_state_outcomes),
        judged_artifact=judged_artifact,
        evidence=evidence,
    )
    rebuilt = label_key_of(rated.evidence, criterion if criterion is not None else judged.dim)
    if rebuilt != (judged.output_fingerprint, judged.criterion_fingerprint):
        return (
            "the evidence and criterion rebuilt from the run are not the ones the judge's score was stamped with (its "
            "label key differs), so they are not what the rater read"
        )
    return rated


__all__ = ["RatingStore", "rate_result", "rate_unit"]
