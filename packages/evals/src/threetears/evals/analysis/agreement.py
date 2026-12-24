"""Judge-versus-human agreement: how often the judge scored a dimension the way people did.

A judge's consistency across repeats measures its precision; only people can say whether it is
right. People say so in :class:`~threetears.evals.schema.models.CalibrationRating` documents, one
per rater and kind of rater per dimension per result, and this module sets each beside the score the judge gave the
same dimension of the same result and reads the pairs per dimension:

- **n** — the pairs, because a kappa over four of them is a different claim from one over forty;
- **exact agreement** — the share of pairs where the two gave the same score;
- **Cohen's kappa** — the same agreement net of what the two raters' own score distributions would
  produce by chance;
- **quadratic-weighted kappa** — on a 1-5 dimension only, where a 4 against a 5 is a near miss and
  a 1 against a 5 is not. On pass/fail it would be the unweighted number restated, so it is absent.

**Several people, one judge: the judge is set against each person, and the kappas pooled by result.** Cohen's
kappa is a two-rater statistic. Pooling every (judge, person) pair into one table would enter a result two people
rated twice — the judge's score duplicated, the items no longer independent — and read the people's
disagreement with each other as the judge's with them. So each person's kappa is computed over the results
that person rated, and the dimension's kappa (and weighted kappa) is the mean of those per-person kappas
**weighted by the results each person measured, each distinct result carrying weight 1** split evenly across
the people who rated it: a person's weight is the sum over their ratings of ``1 / (people who rated that
result)``. The figure therefore weighs what the evidence tiers' floor counts (distinct results), and neither a
small rater nor many small raters can carry it: 20 ratings at 0.44 beside five annotators who each matched the
judge on the same 3 shared anchors read 0.51, where an unweighted mean (0.91) or a pair-weighted one (0.68) put
the judge over the ``calibrated`` bar on the strength of three results. With one person it is Cohen's kappa. A
person whose kappa is undefined (every pair one score — which includes a person who agreed with the judge
perfectly on a constant score) is EXCLUDED from the mean before the weights are split, so such agreement does not
raise it, and results only they rated are not among ``results`` and carry no weight; the dimension's kappa is
undefined only when every person's is. ``n`` and ``exact_agreement`` stay per rating — counts, which nothing
double-weights. ``results`` is the distinct results the pooled kappa covers, and it is what the evidence tiers'
floor counts (:mod:`threetears.evals.kernel.evidence_tiers`).

**One group per dimension, scale and judge** (:class:`JudgeKey`). The judge is the model that served the
score (:attr:`~threetears.evals.schema.models.RubricScore.served_model`), the versioned judge config
that asked for it (the result's ``judge_config_ids``: a config's id, or ``builtin:<sha12>`` for the built-in
prompt, by its wording; ``None`` = no judge identity was recorded, as on a score made outside a judge phase,
never the same judge as a ``builtin:`` one), the temperature the
call was sent at (:attr:`~threetears.evals.schema.models.RubricScore.judge_temperature`) AND the request settings it was
sent with (:attr:`~threetears.evals.schema.models.RubricScore.judge_sent_settings`: a client may send the closest
setting a model accepts, so one model asked alike can be sent two ways), so a campaign
sweeping its judge — model, prompt, sampling or request — reads each judge's agreement separately: pooling them would
credit one judge with the other's calibration, which is the comparison a judge swap is decided on. A dimension rated on a
scale it was later moved off is two groups for the same reason.

**A label is found by its result and by what was read** (#628). A rating carries the label key of the score it
rated (:class:`~threetears.evals.schema.models.LabelKey`: the fingerprint of the judged output and of the
criterion), and each judge score carries its own. So a rating pairs with its own result's score, AND with every
other result's score whose key is the same — a byte-identical output judged on the same criterion, in another
run, under another judge, or on a result whose own record has since changed. **A label enters each judge's
agreement once.** Within one :class:`JudgeKey` group a rating pairs at most once: with its own result when that
result is in the group, otherwise with the first matching result in the order the results were handed in. Found by
both routes (its own result also matches its key), or on several identical outputs scored by one judge, it is
still one person's one answer, and counting it per copy would inflate ``n`` and the distinct results the
``calibrated`` floor counts with no further human judgement. A rating whose key reached a judged result is paired
even when its own result is gone; one with no key (rated before scores were stamped) is read by its result alone.

**A rating that cannot be paired is named, never dropped.** Its result may have been deleted, or
re-judged without that dimension, or the dimension's scale may have changed since it was rated; each
is listed with which, so a dimension's n can be reconciled with the ratings people actually wrote.

**Only a person's rating is agreement with people.** A rating an agent wrote (``rater_kind="agent"``) is
another model's opinion of the same output, so it is listed as ``rated_by_an_agent`` and never pooled
into a dimension's pairs, its kappa or its raters.

**A unit dimension's judge is read against people apart** (:func:`unit_judge_agreement`, #1566). It scores each unit of a
result, and a person's label of one is a :class:`~threetears.evals.schema.models.UnitRating`. The matching rule is the
one above over units: a label pairs with the judge's score of that unit only where the two carry one label key, never
by the unit's index alone, and with the score of every byte-identical unit, once per judge. The figures are the same
statistic, and a result is still what they count: several units of one result are one result in ``results`` and in the
kappas' weights, and one rater's units of it enter the interval as one measurement, taken as fully dependent
(:func:`agreement_interval`), since they come of one output judged in one cell.

Pure: the caller hands in the ratings and the results they rate, and nothing here reads storage.
The bundle and the judge profiles both read agreement through :func:`judge_agreement`, so the two never
compute it two ways.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Final, Literal, NamedTuple

from pydantic import Field

from threetears.evals.kernel.claims.readings import claim_judge_config_id, claim_reading_question
from threetears.evals.analysis.stats import (
    KappaMoments,
    cohen_kappa,
    kappa_moments,
    t_critical_two_sided,
)
from threetears.evals.schema.base import EvalDocumentModel
from threetears.evals.kernel.evidence_tiers import (
    JudgedEvidenceTier,
    JudgeEvidenceTier,
    agreement_statistic,
    calibration_criterion,
    separation_criterion,
    tier_of,
    weakest_judged_tier,
)
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.schema.models import (
    SCALES,
    ClientRequestSettings,
    JudgeTemperature,
    RubricScale,
    request_settings_order,
)

if TYPE_CHECKING:
    from threetears.evals.kernel.result_reading import RepeatView, ResultView, ScoreView, SecondJudgingView
    from threetears.evals.schema.models import (
        CalibrationRating,
        LabelKey,
        RaterKind,
        UnitRating,
    )


#: Why a rating has no judge score to be read against.
UnpairedReason = Literal["result_unresolved", "dimension_unscored", "scale_changed", "rated_by_an_agent"]


class JudgeKey(NamedTuple):
    """Who judged a reading: the dimension, its scale, the model that served the score, the config that asked, the
    temperature the call was sent at and the request settings it was sent with.

    The one key both agreements group by, the tiers are listed by, and a reading looks its tier up by — so a
    measurement of one judge can never stand in for another's. A temperature of ``None`` — a score made outside a
    judge phase, or a judge-kind trial whose call returned no completion to read it from — is its own group: an
    unknown judge, never a match for a recorded temperature.

    ``judge_sent_settings`` is the settings' canonical form (:func:`sent_settings_key`), a string so the key stays
    hashable; :func:`sent_settings_from_key` reads it back. ``None`` is unverified — the client did not report what it
    sent — and is its own group too: the same model asked alike but sent a reasoning budget in one call and an effort
    word in another, or sent something nobody recorded, is not shown to be one judge.

    ``per_unit`` is whether it was asked of one unit of an output (a unit dimension) and not of the whole. One judge may
    be asked one criterion both ways, by two templates, and how it reads a whole output does not show how it reads a
    unit: so each is its own group, and neither's agreement, tier or stored profile is ever read for the other.
    """

    rubric_dim: str
    scale: RubricScale
    judge_model: str | None
    judge_config_id: str | None
    judge_temperature: JudgeTemperature | None = None
    judge_sent_settings: str | None = None
    per_unit: bool = False


def sent_settings_key(settings: ClientRequestSettings | None) -> str | None:
    """Request settings as a :class:`JudgeKey` holds them: their canonical JSON, or ``None`` when unverified.

    :param settings: What a judge call was sent with, as its score recorded it (``None`` = unverified).
    :return: The canonical form (:func:`~threetears.evals.schema.models.request_settings_order`), or ``None``.
    """
    return None if settings is None else request_settings_order(settings)


def sent_settings_from_key(key: str | None) -> ClientRequestSettings | None:
    """A :class:`JudgeKey`'s ``judge_sent_settings`` read back as the settings, for a row that names them.

    :param key: The canonical form, as :func:`sent_settings_key` made it, or ``None``.
    :return: The settings, or ``None`` (unverified).
    """
    return None if key is None else ClientRequestSettings.model_validate_json(key)


def sent_settings_level(scores: Iterable[ScoreView | None]) -> tuple[str, ...] | None:
    """The distinct request settings ``scores``' calls were sent with, as canonical forms in canonical order.

    How a judge that made many calls is named by what it was sent: a second-judge pass (:func:`inter_judge_agreement`,
    :func:`~threetears.evals.analysis.judge_drift`), and a run's judge in the campaign bundle's judge-change reading,
    which pairs a pass with the run judged as it was by this one reading. A ``None`` among ``scores`` is an answer
    with no score (a failed call, or one that could not tell), which says nothing about what was sent and is passed
    over.

    :param scores: The scores, as the calls that made them recorded what they were sent with.
    :return: Each distinct value's canonical form (:func:`~threetears.evals.schema.models.request_settings_order`),
        sorted; ``None`` when any score is unverified (its client did not report what it sent) or there is no score: a
        partial record is not reported as the part that is known.
    """
    sent: set[str] = set()
    for score in scores:
        if score is None:
            continue
        if score.judge_sent_settings is None:
            return None
        sent.add(request_settings_order(score.judge_sent_settings))
    return tuple(sorted(sent)) or None


def sent_settings_from_level(level: tuple[str, ...] | None) -> list[ClientRequestSettings] | None:
    """A :func:`sent_settings_level` read back as the settings, for a row that names them.

    :param level: The canonical forms, as :func:`sent_settings_level` made them, or ``None``.
    :return: The settings in canonical order, or ``None`` (unverified).
    """
    return None if level is None else [ClientRequestSettings.model_validate_json(form) for form in level]


def judge_key(result: ResultView, dim: str) -> JudgeKey | None:
    """The judge behind ``result``'s score on ``dim``, or None when it holds no score there.

    :param result: The result.
    :param dim: The dimension, as its score spells it.
    :return: The key: the score's scale, served model and temperature, and the config the result records as having
        scored the dim.
    """
    score = result.judge_score(dim)
    if score is None:
        return None
    return JudgeKey(
        dim,
        score.scale,
        score.served_model,
        result.judge_config_ids.get(dim),
        score.judge_temperature,
        sent_settings_key(score.judge_sent_settings),
    )


def unit_judge_keys(result: ResultView, dim: str) -> list[JudgeKey]:
    """The judges behind a cell's rate on a unit dimension: one key per judge that scored any of its units.

    Each unit's call is the dimension's ordinary rubric call over one unit, so its key is a rubric dimension's: the
    dimension, its scale, the served model, the config that asked every unit, the temperature and settings; and that it
    was asked per unit. A cell
    whose units two judges scored (a fallback model served a retry) names both, so its arm carries the weaker tier.

    :param result: The result.
    :param dim: The unit dimension.
    :return: The keys, in the order the units first name them; empty where the cell holds no scored unit.
    """
    scores = result.unit_scores.get(dim)
    if scores is None:
        return []
    return list(
        dict.fromkeys(
            _unit_judge_key(dim, scores.judge_config_id, unit.score) for unit in scores.units if unit.score is not None
        )
    )


def _unit_judge_key(dim: str, judge_config_id: str, score: ScoreView) -> JudgeKey:
    """The judge behind one unit's score on ``dim``: what served it, under the config that asked every unit."""
    return JudgeKey(
        dim,
        score.scale,
        score.served_model,
        judge_config_id,
        score.judge_temperature,
        sent_settings_key(score.judge_sent_settings),
        per_unit=True,
    )


def claim_judge_keys(result: ResultView, reading: str, *, criterion: str) -> list[JudgeKey]:
    """The judges behind a cell's value on a claim reading: one key per judge whose calls decided its claims.

    A claim reading rests on pass/fail answers to one question (``<criterion>.true`` for truth, ``<criterion>.grounded``
    for groundedness), asked by the criterion's built-in prompts under its fingerprint
    (``claims:<criterion>@<sha12>``). A cell whose claims two judge keys decided (a fallback model served a retry)
    names both, so its arm can only carry the tier of the weaker.

    :param result: The result.
    :param reading: The claim reading's name.
    :param criterion: The criterion it reads.
    :return: The keys; empty where the criterion has no tally on the result, or its tally decided no claim.
    """
    tally = result.claim_tallies.get(criterion)
    if tally is None:
        return []
    question = claim_reading_question(reading, criterion=criterion)
    config = claim_judge_config_id(criterion, tally.criterion_fingerprint)
    return [
        JudgeKey(
            question,
            "pass_fail",
            entry.served_model,
            config,
            entry.judge_temperature,
            sent_settings_key(entry.judge_sent_settings),
        )
        for entry in tally.by_judge
    ]


def judge_sort_key(key: JudgeKey) -> tuple[str, str, str, str, str, str, str]:
    """Order keys by dimension, scale, judge, config, temperature and sent settings, an unnamed judge, the built-in
    prompt, an unrecorded temperature or unverified settings first; then whole outputs before units.

    :param key: The judge.
    :return: The sort key.
    """
    temperature = key.judge_temperature
    return (
        key.rubric_dim,
        key.scale,
        key.judge_model or "",
        key.judge_config_id or "",
        "" if temperature is None else str(temperature),
        key.judge_sent_settings or "",
        "unit" if key.per_unit else "",
    )


def judge_key_of(entry: DimensionAgreement | SelfAgreementDimension | JudgeEvidenceTier) -> JudgeKey:
    """The judge an agreement row or a tier was measured for, read back off its fields.

    :param entry: The row or tier.
    :return: Its :class:`JudgeKey`.
    """
    return JudgeKey(
        entry.rubric_dim,
        entry.scale,
        entry.judge_model,
        entry.judge_config_id,
        entry.judge_temperature,
        sent_settings_key(entry.judge_sent_settings),
        # No unit's score is repeated by a run, so a self-agreement row is always a whole output's.
        per_unit=not isinstance(entry, SelfAgreementDimension) and entry.per_unit,
    )


class DimensionAgreement(EvalDocumentModel):
    """How one judge's scores on one dimension agreed with people's ratings of the same results."""

    rubric_dim: str = Field(min_length=1, description="The judged dimension.")
    scale: RubricScale = Field(description="The scale both sides scored it on.")
    judge_model: str | None = Field(
        description=(
            "The model that served the judge's scores, as the provider named it. None = the responses named no "
            "model, so which judge these pairs calibrate is unknown — never read as a match for a named one."
        ),
    )
    judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked for the scores, or a ``builtin:`` id = the built-in prompt, by its "
            "wording."
            " None = no judge identity was recorded (a score made outside a judge phase): an unknown judge, never "
            "the same as a recorded one."
        ),
    )
    judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description=(
            "The temperature the judge's calls were sent at ('model_default' = sent none, the model refusing one); "
            "None = scores made outside a judge phase, which no call sampled: an unknown judge, never a match."
        ),
    )
    judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the judge's calls were sent with, as each score recorded them (``RubricScore.judge_sent_settings``); "
            "None = unverified, the client not reporting them: an unknown judge, never a match for a recorded one."
        ),
    )
    per_unit: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Whether the scores are of units of results, on a unit dimension; left out where they are of whole results.",
    )
    n: int = Field(
        ge=1,
        description=(
            "Pairs read: one per rating, so two raters of one result are two pairs. The kappas are per person and "
            "pooled by result (see `kappa`), so this count enters no kappa twice."
        ),
    )
    results: int = Field(
        ge=0,
        description=(
            "The distinct results rated by the people whose kappa entered `kappa` — what the `calibrated` tier's "
            "floor counts. 0 when every person's kappa is undefined."
        ),
    )
    raters: list[str] = Field(
        min_length=1, description="Every person whose ratings are among the pairs, sorted; never an agent."
    )
    exact_agreement: float = Field(
        ge=0.0, le=1.0, description="The share of pairs where judge and person gave the same score."
    )
    one_verdict: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Whether, for every person, one side gave every pair one score: the kappas are then 0 or undefined whatever "
            "the two agreed on. Left out while False."
        ),
    )
    kappa: float | None = Field(
        description=(
            "Cohen's kappa, unweighted, of the judge against each person over the results that person rated, "
            "then the mean over people weighted by result: each distinct result weighs 1, split across the people "
            "who rated it, so many people re-rating a few shared results weigh those few results and no more "
            "(with one person, Cohen's kappa). A person whose kappa is "
            "undefined is excluded from the mean. None when every person's is undefined — chance alone predicts "
            "no disagreement, judge and person giving one and the same score to every pair — where it is "
            "undefined, not perfect."
        ),
    )
    weighted_kappa: float | None = Field(
        description=(
            "Cohen's kappa with quadratic weights over the 1-5 scale, per person and pooled as `kappa` is. None on "
            "pass/fail, where it equals `kappa`, and wherever every person's is undefined."
        ),
    )
    agreement_interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The confidence bounds the `calibrated` tier is decided on — a one-sided 95% lower and a one-sided 97.5% "
            "upper bound (`agreement_interval`) — on the figure it reads (`weighted_kappa` on 1-5, `kappa` on "
            "pass/fail), over the distinct results — `agreement_interval`. None when that figure is undefined or "
            "rests on fewer than two results."
        ),
    )


class UnpairedRating(EvalDocumentModel):
    """A rating with no judge score to set it against, and why."""

    rating_id: str = Field(min_length=1, description="The rating.")
    result_id: str = Field(min_length=1, description="The result it rates.")
    rubric_dim: str = Field(min_length=1, description="The dimension it rates.")
    rater: str = Field(min_length=1, description="Who rated.")
    unit: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The unit it rates, of a unit dimension's rating; None (left out) on a rating of the result.",
    )
    reason: UnpairedReason = Field(
        description=(
            "`result_unresolved`: the rated result is not among those read (deleted since, or not a member of what "
            "was read). `dimension_unscored`: the result carries no judge score on the dimension now (re-judged "
            "without it), or, of a unit, none of the text the rater read. `scale_changed`: the judge's score is on another scale than the rating. "
            "`rated_by_an_agent`: an agent wrote it, so it is another model's opinion, never a person's agreement "
            "with the judge."
        ),
    )


class JudgeAgreement(EvalDocumentModel):
    """Every rating read, paired with the judge where it can be, and agreement per dimension and judge."""

    ratings_read: int = Field(default=0, ge=0, description="Every rating read: the pairs plus the unpaired.")
    dimensions: list[DimensionAgreement] = Field(
        default_factory=list,
        description=(
            "One per (dimension, scale, judge, judge config) with at least one pair, ordered by those four. Empty "
            "when nobody rated anything — the judge is then uncalibrated against people, which is a state, not a "
            "zero."
        ),
    )
    unpaired: list[UnpairedRating] = Field(
        default_factory=list, description="Ratings that could not be paired, in the order they were read."
    )


class _Pair(NamedTuple):
    """One pair either agreement reads: the judge's score, the other side's answer, who gave it, and about what.

    ``other`` is None for a repeat that answered "can't tell" — a pair whose second half is no score at all.
    """

    judge: int
    other: int | None
    rater: str
    result_id: str


class RatedPair(NamedTuple):
    """One rating beside the judge's score it was read against, and the result the score is of."""

    result_id: str
    judge: int
    rater: int


class _PairedRatings(NamedTuple):
    """Every rating read, as :func:`_paired` sorted it: the pairs per judge, the unpaired, and the count."""

    groups: dict[JudgeKey, list[_Pair]]
    unpaired: list[UnpairedRating]
    read: int


class _JudgedPlace(NamedTuple):
    """One judge score where it stands: on a result's dimension, or on one unit of it."""

    result_id: str
    unit: int | None
    score: ScoreView
    judge: JudgeKey


def _paired[R: (CalibrationRating, UnitRating)](
    ratings: Iterable[R],
    own: Callable[[R], _JudgedPlace | UnpairedReason],
    by_label: Mapping[LabelKey, Sequence[_JudgedPlace]],
    *,
    unit_of: Callable[[R], int | None],
    rated_by: RaterKind,
) -> _PairedRatings:
    """Pair each rating with the judge's score of what it rates, there or on the same output — the ONE matching rule.

    ``rated_by`` is whose ratings are paired: people's, or agents' (a reference reviewer's answers, read apart as
    agreement with that model). A rating of the other kind is listed unpaired, never pooled.

    A rating pairs with the score where it was given, then with every other score carrying its label key (#628),
    entering each judge (:class:`JudgeKey`) once; it is unpaired only when it entered none, with the reason its own
    place gives. See the module docstring.

    :param ratings: The ratings to read.
    :param own: The score a rating was given on, or why there is none.
    :param by_label: Every stamped score a label may reach, by its label key, in result order.
    :param unit_of: The unit a rating rates; None for one of a result.
    :param rated_by: Whose ratings are paired.
    :return: The pairs grouped by judge, the ratings that could not be paired (and why), and how many were read.
    :raises ValueError: An agreement with agents is handed a person's rating.
    """
    groups: dict[JudgeKey, list[_Pair]] = {}
    unpaired: list[UnpairedRating] = []
    read = 0
    for rating in ratings:
        read += 1
        # Before anything is paired: an agent's rating is not a person's, whatever it would pair with.
        if rating.rater_kind != rated_by:
            if rated_by != "person":
                raise ValueError(
                    f"an agreement with {rated_by} ratings reads those alone; {rating.id!r} is a {rating.rater_kind}'s"
                )
            unpaired.append(_unpaired(rating, "rated_by_an_agent", unit_of(rating)))
            continue
        # The judges this label has entered: one entry per judge, whichever route found it.
        entered: set[JudgeKey] = set()
        given_on = own(rating)
        if isinstance(given_on, _JudgedPlace):
            groups.setdefault(given_on.judge, []).append(
                _Pair(given_on.score.score, rating.score, rating.rater, given_on.result_id)
            )
            entered.add(given_on.judge)
        if rating.label_key is not None:
            for place in by_label.get(rating.label_key, ()):
                # Where it was given was read above; a judge it already entered is not entered twice.
                if (place.result_id, place.unit) == (rating.result_id, unit_of(rating)) or place.judge in entered:
                    continue
                if place.score.scale != rating.scale:
                    continue
                groups.setdefault(place.judge, []).append(
                    _Pair(place.score.score, rating.score, rating.rater, place.result_id)
                )
                entered.add(place.judge)
        if not entered:
            assert not isinstance(given_on, _JudgedPlace)  # where it was given paired, or said why not
            unpaired.append(_unpaired(rating, given_on, unit_of(rating)))
    return _PairedRatings(groups, unpaired, read)


def _pair_ratings(
    ratings: Iterable[CalibrationRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> _PairedRatings:
    """Pair each rating with the judge's score on its dimension, on its result or the same output (:func:`_paired`).

    Read by :func:`judge_agreement` and :func:`person_scores_by_result`, so the ratings agreement reads and the
    ratings a prediction-powered estimate combines with the judge's scores are one set (#598).

    :param ratings: The ratings to read.
    :param results: The results they may rate. A rating whose result is not here, and whose label key reaches no
        score here, is unpaired (``result_unresolved``).
    :return: The pairs grouped by judge, the ratings that could not be paired (and why), and how many were read.
    """
    results = list(results)
    by_id = {result.id: result for result in results}

    def own(rating: CalibrationRating) -> _JudgedPlace | UnpairedReason:
        result = by_id.get(rating.result_id)
        if result is None:
            return "result_unresolved"
        score, key = result.judge_score(rating.rubric_dim), judge_key(result, rating.rubric_dim)
        if score is None or key is None:
            return "dimension_unscored"
        return "scale_changed" if score.scale != rating.scale else _JudgedPlace(result.id, None, score, key)

    return _paired(ratings, own, _scores_by_label_key(results), unit_of=lambda _rating: None, rated_by=rated_by)


def _pair_unit_ratings(
    ratings: Iterable[UnitRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> _PairedRatings:
    """Pair each unit's rating with the judge's score of that unit, or of a byte-identical one (:func:`_paired`).

    A unit is found by its index and held to its text: the score there counts only where its label key is the
    rating's, so a label never reads against what another unit, or another cut, holds at its index.

    :param ratings: The unit ratings to read.
    :param results: The results they may rate.
    :return: The pairs grouped by judge, the ratings that could not be paired (and why), and how many were read.
    """
    results = list(results)
    resolved = {result.id for result in results}
    places: dict[tuple[str, str, int], _JudgedPlace] = {}
    by_label: dict[LabelKey, list[_JudgedPlace]] = {}
    for result in results:
        for dim, scores in result.unit_scores.items():
            for unit in scores.units:
                if unit.score is None or (key := unit.score.label_key) is None:
                    continue
                place = _JudgedPlace(
                    result.id, unit.unit, unit.score, _unit_judge_key(dim, scores.judge_config_id, unit.score)
                )
                places[(result.id, dim, unit.unit)] = place
                by_label.setdefault(key, []).append(place)

    def own(rating: UnitRating) -> _JudgedPlace | UnpairedReason:
        if rating.result_id not in resolved:
            return "result_unresolved"
        place = places.get((rating.result_id, rating.rubric_dim, rating.unit))
        if place is None or place.score.label_key != rating.label_key:
            return "dimension_unscored"
        return "scale_changed" if place.score.scale != rating.scale else place

    return _paired(ratings, own, by_label, unit_of=lambda rating: rating.unit, rated_by=rated_by)


def judge_agreement(
    ratings: Iterable[CalibrationRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> JudgeAgreement:
    """Pair each rating with the judge's score on its dimension, on its result or the same output, and read agreement.

    By default the agreement is with people: an agent's rating is listed unpaired. ``rated_by="agent"`` reads the
    judge against agents' ratings alone (a reference reviewer's answers to a blind read), which is agreement with
    that model and is never presented as agreement with people; every rating handed in must then be an agent's.

    :param ratings: The ratings to read.
    :param results: The results they may rate. A rating whose result is not here, and whose label key reaches no
        score here, is unpaired (``result_unresolved``), so hand in every result the ratings were read for.
    :return: The agreement per (dimension, scale, judge, judge config), and the ratings that could not be paired.
    :raises ValueError: ``rated_by="agent"`` and a rating that is a person's.
    """
    return _agreement_of(_pair_ratings(ratings, results, rated_by=rated_by))


def unit_judge_agreement(
    ratings: Iterable[UnitRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> JudgeAgreement:
    """How each unit dimension's judge agreed with people on the units they labelled: :func:`judge_agreement` over units.

    Read apart from agreement on whole results, never pooled with it: a rating of a unit and a rating of a result are
    two document types, and neither reading is handed the other's.

    :param ratings: The unit ratings to read.
    :param results: The results whose units they may rate.
    :param rated_by: As :func:`judge_agreement`.
    :return: The agreement per (dimension, scale, judge, judge config): ``n`` the units paired, ``results`` the distinct
        results they are of. And the ratings that could not be paired, each naming its unit.
    :raises ValueError: As :func:`judge_agreement`.
    """
    return _agreement_of(_pair_unit_ratings(ratings, results, rated_by=rated_by))


def _agreement_of(paired: _PairedRatings) -> JudgeAgreement:
    """The agreement paired ratings give, per judge, and those that could not be paired."""
    groups, unpaired, read = paired
    dimensions = []
    for key in sorted(groups, key=judge_sort_key):
        numbers = _agreement_numbers(key.scale, groups[key])
        dimensions.append(
            DimensionAgreement(
                rubric_dim=key.rubric_dim,
                scale=key.scale,
                judge_model=key.judge_model,
                judge_config_id=key.judge_config_id,
                judge_temperature=key.judge_temperature,
                judge_sent_settings=sent_settings_from_key(key.judge_sent_settings),
                per_unit=key.per_unit,
                n=numbers.n,
                results=numbers.results,
                raters=numbers.raters,
                exact_agreement=numbers.exact_agreement,
                one_verdict=numbers.one_verdict,
                kappa=numbers.kappa,
                weighted_kappa=numbers.weighted_kappa,
                agreement_interval=numbers.interval,
            )
        )
    return JudgeAgreement(ratings_read=read, dimensions=dimensions, unpaired=unpaired)


def rated_pairs(
    ratings: Iterable[CalibrationRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> dict[JudgeKey, list[RatedPair]]:
    """The pairs :func:`judge_agreement` reads, by judge: what a table of the two sides' scores is counted from.

    :param ratings: As :func:`judge_agreement`.
    :param results: As :func:`judge_agreement`.
    :param rated_by: As :func:`judge_agreement`.
    :return: Each judge's pairs, in the order the ratings were read.
    :raises ValueError: As :func:`judge_agreement`.
    """
    return _pairs_of(_pair_ratings(ratings, results, rated_by=rated_by))


def rated_unit_pairs(
    ratings: Iterable[UnitRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> dict[JudgeKey, list[RatedPair]]:
    """The pairs :func:`unit_judge_agreement` reads, by judge, as :func:`rated_pairs` gives a result's.

    :param ratings: As :func:`unit_judge_agreement`.
    :param results: As :func:`unit_judge_agreement`.
    :param rated_by: As :func:`unit_judge_agreement`.
    :return: Each judge's pairs, in the order the ratings were read.
    :raises ValueError: As :func:`unit_judge_agreement`.
    """
    return _pairs_of(_pair_unit_ratings(ratings, results, rated_by=rated_by))


def _pairs_of(paired: _PairedRatings) -> dict[JudgeKey, list[RatedPair]]:
    """Each judge's pairs, a rating always giving a score."""
    return {
        key: [RatedPair(pair.result_id, pair.judge, pair.other) for pair in pairs if pair.other is not None]
        for key, pairs in paired.groups.items()
    }


def person_scores_by_result(
    ratings: Iterable[CalibrationRating], results: Iterable[ResultView], *, rated_by: RaterKind = "person"
) -> dict[tuple[str, str], list[int]]:
    """Every person's score of a judged dimension of a result, keyed ``(result_id, dimension)`` — the human labels.

    Exactly the pairs :func:`judge_agreement` reads (a person's rating, of a result read, on a dimension its judge
    scores on the rating's scale), so an agent's rating, a rating of a result not read and a rating on a changed
    scale label nothing here either. What a prediction-powered estimate combines with the judge's scores (#598).

    A label found by what was read (#628) labels the result it reached: a rating of one result whose label key
    another result's score carries is that other result's person score too. Because the pairing enters each judge
    once, a label labels at most one result per judge — so an arm, whose results share a judge, never counts one
    person's answer on several byte-identical outputs as several labels.

    :param ratings: The ratings to read.
    :param results: The results they may rate.
    :return: Every person's score per rated ``(result_id, dimension)``, in the order the ratings were read; a result
        two people rated carries both.
    """
    scores: dict[tuple[str, str], list[int]] = {}
    for key, pairs in _pair_ratings(ratings, results, rated_by=rated_by).groups.items():
        for pair in pairs:
            if pair.other is not None:
                scores.setdefault((pair.result_id, key.rubric_dim), []).append(pair.other)
    return scores


def _scores_by_label_key(results: Sequence[ResultView]) -> dict[LabelKey, list[_JudgedPlace]]:
    """Every stamped judge score of a whole result, by the output and criterion it was given on, in result order.

    :param results: The results read.
    :return: ``{label_key: [its place, ...]}`` over every judge score — rubric dimensions and the two dual-score
        axes — that carries a key. A score with none (one restated from a judge trial) is absent, and so is a unit's
        (:func:`_pair_unit_ratings`).
    """
    found: dict[LabelKey, list[_JudgedPlace]] = {}
    for result in results:
        for score in (*result.rubric_scores, result.transcript_score, result.outcome_score):
            if score is None or (label := score.label_key) is None:
                continue
            if (judge := judge_key(result, score.dim)) is not None:
                found.setdefault(label, []).append(_JudgedPlace(result.id, None, score, judge))
    return found


def _unpaired(rating: CalibrationRating | UnitRating, reason: UnpairedReason, unit: int | None) -> UnpairedRating:
    """Name a rating that has no judge score to be read against, and why."""
    return UnpairedRating(
        rating_id=rating.id,
        result_id=rating.result_id,
        rubric_dim=rating.rubric_dim,
        rater=rating.rater,
        unit=unit,
        reason=reason,
    )


#: The category a "can't tell" repeat is read in: off the scale, so maximally far from every score.
_CANNOT_TELL_CATEGORY = -1


class _AgreementNumbers(NamedTuple):
    """One group's agreement, as both reads compute it."""

    n: int
    results: int
    raters: list[str]
    exact_agreement: float
    kappa: float | None
    weighted_kappa: float | None
    cannot_tell: int
    interval: tuple[float, float] | None
    one_verdict: bool


def _agreement_numbers(scale: RubricScale, pairs: Sequence[_Pair]) -> _AgreementNumbers:
    """Read one group's pairs: the ONE computation calibration and self-agreement share.

    Each rater's Cohen's kappa over the pairs that rater gave, then the mean of the defined ones weighted by
    result — each distinct result weighing 1, split across the raters that measured it (see the module docstring and
    :mod:`threetears.evals.kernel.evidence_tiers`); on a 1-5 scale the same with quadratic weights. A "can't tell"
    answer is its own category, maximally far from every score, and a disagreement in exact agreement. ``results``
    counts the distinct results among the raters whose kappa is defined — the raters the pooled figure actually rests
    on.

    :param scale: The group's scale.
    :param pairs: At least one.
    :return: The numbers.
    """
    low, high = SCALES[scale].scores
    categories = list(range(low, high + 1))
    by_rater: dict[str, list[_Pair]] = {}
    for pair in pairs:
        by_rater.setdefault(pair.rater, []).append(pair)

    def kappas(weights: Literal["none", "quadratic"]) -> list[tuple[float | None, list[_Pair]]]:
        return [
            (
                cohen_kappa(
                    [(p.judge, _CANNOT_TELL_CATEGORY if p.other is None else p.other) for p in own],
                    categories,
                    weights=weights,
                    unordered=[_CANNOT_TELL_CATEGORY],
                ),
                own,
            )
            for own in by_rater.values()
        ]

    plain = kappas("none")
    weights: Literal["none", "quadratic"] = "quadratic" if scale == "ordinal" else "none"
    figure = kappas("quadratic") if scale == "ordinal" else plain
    covered = {pair.result_id for kappa, own in figure for pair in own if kappa is not None}
    pooled = _pooled_kappa(figure)
    interval = None
    if pooled is not None:
        moments = [
            (
                kappa_moments(
                    [(p.judge, _CANNOT_TELL_CATEGORY if p.other is None else p.other) for p in own],
                    categories,
                    weights=weights,
                    unordered=[_CANNOT_TELL_CATEGORY],
                ),
                [p.result_id for p in own],
            )
            for kappa, own in figure
            if kappa is not None
        ]
        interval = agreement_interval(pooled, [(m, ids) for m, ids in moments if m is not None])
    return _AgreementNumbers(
        n=len(pairs),
        results=len(covered),
        raters=sorted(by_rater),
        exact_agreement=sum(1 for p in pairs if p.other is not None and p.judge == p.other) / len(pairs),
        kappa=_pooled_kappa(plain),
        weighted_kappa=pooled if scale == "ordinal" else None,
        cannot_tell=sum(1 for p in pairs if p.other is None),
        interval=interval,
        one_verdict=all(1 in (len({p.judge for p in own}), len({p.other for p in own})) for own in by_rater.values()),
    )


#: The one-sided confidence of the bound a tier is AWARDED on: a criterion is met only when its lower bound at
#: this confidence reaches the bar, so a judge exactly at the bar is awarded the tier at most 5% of the time, where
#: each result is its own case. Measured at most 3.6% at 20-40 results (``tests/test_simulated_agreement.py``).
#: Results clustered by case raise it: two results a case whose judge errors coincide, as a blind read of pairs
#: gives, measure 5.3% at 20 cases and about 7% at 60 to 120 (``docs/open-problems.md``, "Two results of one case
#: count as two").
TIER_LOWER_CONFIDENCE: Final = 0.95

#: The one-sided confidence of the bound a criterion is MISSED on: not met only when its upper bound at this
#: confidence is below the bar. Stricter than the lower bound's, because the score interval's upper side runs
#: looser than nominal on few results: at 95% it showed a judge at the bar below it up to 8% of the time; at
#: 97.5% at most about 5%.
TIER_UPPER_CONFIDENCE: Final = 0.975


def agreement_interval(
    estimate: float, raters: Sequence[tuple[KappaMoments, Sequence[str]]]
) -> tuple[float, float] | None:
    """The bounds a tier is decided on: a score interval on a pooled agreement figure, over its distinct results.

    ``(lower, upper)``: the lower end a one-sided :data:`TIER_LOWER_CONFIDENCE` bound, the upper end a one-sided
    :data:`TIER_UPPER_CONFIDENCE` bound. A tier is a one-sided claim (the judge is at least this good), so it is
    awarded on a one-sided bound.

    **Why a score interval.** Compared by seeded simulation over six marginals at 20-40 results
    (``docs/reading-reports.md`` carries the table): the large-sample analytic standard error of weighted kappa
    (Fleiss, Cohen and Everitt) read on t, and a bootstrap over results (percentile and BCa), awarded the tier
    to a judge at the bar 5-34% of the time and covered the truth as little as half the time, because their
    spread is read off the estimate and shrinks to nothing when a few results happen to agree. A score
    interval holds each candidate value ``κ0`` to the spread kappa WOULD have there — the set of ``κ0`` the
    estimate is within ``t`` of — the Wilson interval's construction, which it reduces to on pass/fail.

    **The spread at ``κ0``.** Kappa is ``1 - D / D_e``: ``D`` the mean disagreement cost over the items, ``D_e``
    the cost chance gives the two raters' marginals. At ``κ0`` the mean cost is ``(1 - κ0) D_e``, and a cost
    ``c`` in ``[0, 1]`` with mean ``m`` has variance ``E[c²] - m²`` with ``E[c²] = ρ m``, where ``ρ`` is how
    large a disagreement is when there is one. On pass/fail every disagreement costs 1 (``ρ = 1``, Wilson
    exactly, with no model). On 1-5 ``ρ`` is the larger of what the observed disagreements show and what
    chance disagreements would (``E_chance[c²] / D_e``), so a judge that agrees exactly or by near misses
    is not credited with a spread its few observed disagreements cannot show, and one that reverses the
    scale is held to the spread it does show. Reading ``ρ`` off the observed disagreements alone awarded the
    tier at the bar 8-18% of the time.

    **Pooled by result, the result the cluster.** Each rater's kappa enters the figure at its result weight
    (each distinct result weighing 1, split across the raters measuring it — :func:`_pooled_kappa`). Results
    are independent; the raters of one result are not — two people who both see the judge misjudge a result
    both disagree with it. Their contributions to a shared result are added at the correlation their centred
    costs show across the results they share, pooled over every pair of raters and held to ``[0, 1]``. Seeded
    simulation with two raters who copy the same truth (correlation 1) held the tier's size at 4.6%, where
    adding them as independent reached 9.5%. With no result shared the question does not arise. The
    multiplier is Student's t on ``results - 1`` degrees of freedom.

    **One rater's several items of one result** (the units of it they labelled) are one measurement of it, taken as fully
    dependent: their contributions are added before anything else is, so ten units of one result narrow the interval no
    more than that result can, and the degrees of freedom stay the results'. How two raters' costs on a result go
    together is then read on each rater's mean cost there.

    :param estimate: The pooled figure the interval is around — it always lies inside.
    :param raters: Per rater whose kappa entered the figure: its disagreement moments under the figure's cost
        (with each item's cost), and the result each of its pairs is about.
    :return: ``(lower, upper)``, or None when fewer than two distinct results carry the figure.
    """
    defined = [(moments, ids) for moments, ids in raters if moments.expected > 0]
    measurers: dict[str, int] = {}
    for _, ids in defined:
        for result_id in ids:
            measurers[result_id] = measurers.get(result_id, 0) + 1
    if len(measurers) < 2:
        return None
    weights = [sum(1 / measurers[result_id] for result_id in ids) for _, ids in defined]
    total = sum(weights)
    # Per rater: its coefficient in the pooled figure per pair, its chance cost, and its disagreement size.
    shapes = []
    for (moments, _), weight in zip(defined, weights, strict=True):
        observed_size = moments.observed_square / moments.observed if moments.observed > 0 else 0.0
        size = max(moments.expected_square / moments.expected, observed_size)
        shapes.append((weight / total / (moments.n * moments.expected), moments.expected, size))
    # Who measured each result, each rater with how many items of it they measured.
    on_result: dict[str, list[tuple[int, int]]] = {}
    for index, (_, ids) in enumerate(defined):
        for result_id, items in Counter(ids).items():
            on_result.setdefault(result_id, []).append((index, items))
    correlation = _shared_result_correlation(
        defined, {result_id: [index for index, _ in members] for result_id, members in on_result.items()}
    )
    # Results measured by the same raters contribute alike, so each such group is summed once and counted.
    memberships = Counter(tuple(sorted(members)) for members in on_result.values())
    results = len(measurers)

    def outside(candidate: float, critical: float) -> bool:
        spreads = []
        for coefficient, chance, size in shapes:
            mean = (1 - candidate) * chance
            spreads.append(coefficient * math.sqrt(max(size * mean - mean * mean, 0.0)))
        variance = 0.0
        for members, count in memberships.items():
            alone = sum((items * spreads[index]) ** 2 for index, items in members)
            together = sum(items * spreads[index] for index, items in members) ** 2
            variance += count * (alone + correlation * (together - alone))
        return (estimate - candidate) ** 2 > critical * critical * variance

    def edge(limit: float, confidence: float) -> float:
        # Walk out from the estimate to the first value outside, then bisect: the innermost crossing.
        critical = t_critical_two_sided(2 * confidence - 1, results - 1)
        step = 0.05 if limit > estimate else -0.05
        inside = estimate
        while inside != limit:
            probe = min(inside + step, limit) if step > 0 else max(inside + step, limit)
            if outside(probe, critical):
                for _ in range(40):
                    middle = (inside + probe) / 2
                    if outside(middle, critical):
                        probe = middle
                    else:
                        inside = middle
                return inside
            inside = probe
        return limit

    return (
        edge(min(-1.0, estimate), TIER_LOWER_CONFIDENCE),
        edge(max(1.0, estimate), TIER_UPPER_CONFIDENCE),
    )


def _shared_result_correlation(
    defined: Sequence[tuple[KappaMoments, Sequence[str]]], on_result: Mapping[str, Sequence[int]]
) -> float:
    """How alike two raters' disagreements with the judge are on a result both measured: pooled, held to [0, 1].

    Each rater's per-item costs centred on its own mean (the mean of them where a rater measured several items of a
    result), cross-multiplied over every pair of raters sharing a result and normalised — one correlation for the
    figure. 1 (the bound) when no result is shared, where it multiplies nothing.
    """
    costs: dict[tuple[int, str], list[float]] = {}
    for index, (moments, ids) in enumerate(defined):
        for result_id, cost in zip(ids, moments.costs, strict=True):
            costs.setdefault((index, result_id), []).append(cost - moments.observed)
    centred = {place: sum(held) / len(held) for place, held in costs.items()}
    cross = left = right = 0.0
    for result_id, members in on_result.items():
        for position, first in enumerate(members):
            for second in members[position + 1 :]:
                u, v = centred[(first, result_id)], centred[(second, result_id)]
                cross += u * v
                left += u * u
                right += v * v
    if left == 0 or right == 0:
        return 1.0
    return min(1.0, max(0.0, cross / math.sqrt(left * right)))


def _pooled_kappa(per_rater: Sequence[tuple[float | None, Sequence[_Pair]]]) -> float | None:
    """The mean of the defined per-rater kappas, each rater weighted by the results it measured, or None.

    **Each distinct result carries weight 1**, split evenly across the defined raters that measured it, so a
    rater's weight is the sum over its pairs of ``1 / (defined raters measuring that pair's result)``. The
    figure then weighs exactly what the floor counts: twenty results move it as twenty, however many times a
    few of them were re-measured — whether by one more round of repeats over the same two results, or by five
    annotators rating the same three anchors. Undefined raters are excluded first, so a result only they
    measured carries no weight, matching ``results``.
    """
    defined = [(kappa, own) for kappa, own in per_rater if kappa is not None]
    measurers: dict[str, int] = {}
    for _, own in defined:
        for pair in own:
            measurers[pair.result_id] = measurers.get(pair.result_id, 0) + 1
    weighted = [(kappa, sum(1 / measurers[pair.result_id] for pair in own)) for kappa, own in defined]
    total = sum(weight for _, weight in weighted)
    return sum(kappa * weight for kappa, weight in weighted) / total if total else None


# ---------------------------------------------------------------------------
# The judge against itself
# ---------------------------------------------------------------------------

#: Why a repeated score has no pair to be read in. ``repeat_failed``: the repeat call failed — an
#: infrastructure fault, which says nothing about the judge. ``judge_changed``: a different model
#: served the repeat than served the first score, so the pair would measure two judges' agreement, not
#: one judge's. ``config_changed``: a different judge config answered the repeat than scored the first
#: score — a different prompt is a different judge for the same reason. ``temperature_changed``: the
#: repeat was sent at a different temperature than the first score, or only one of the two recorded one — a
#: different (or unknown) sampling is a different judge too; two that both recorded none pair under an
#: unrecorded temperature, as two unnamed models pair under an unnamed judge. ``settings_changed``: the repeat's call
#: was sent with different request settings than the first score's (a client sent the closest setting a model accepts,
#: and what it chose moved), or only one of the two reported what it sent — a different (or unknown) request is a
#: different judge; two that both reported none pair as unverified alike. (A repeat answering "can't tell" IS paired:
#: declining to score what it once scored is the judge disagreeing with itself.)
UnrepeatedReason = Literal[
    "repeat_failed", "judge_changed", "config_changed", "temperature_changed", "settings_changed"
]


class SelfAgreementDimension(EvalDocumentModel):
    """How one judge's repeated scores on one dimension agreed with its first scores of the same evidence."""

    rubric_dim: str = Field(min_length=1, description="The judged dimension.")
    scale: RubricScale = Field(description="The scale it was judged on.")
    judge_model: str | None = Field(
        description=(
            "The model that served both the first score and its repeat; None when neither response named one, "
            "a judge nobody observed, never read as a match for a named one."
        ),
    )
    judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked both times, or a ``builtin:`` id = the built-in prompt, by its "
            "wording."
            " None = no judge identity was recorded (a score made outside a judge phase): an unknown judge, never "
            "the same as a recorded one."
        ),
    )
    judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description=(
            "The temperature the judge's calls were sent at ('model_default' = sent none, the model refusing one); "
            "None = scores made outside a judge phase, which no call sampled: an unknown judge, never a match."
        ),
    )
    judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the judge's calls were sent with, as each score recorded them (``RubricScore.judge_sent_settings``); "
            "None = unverified, the client not reporting them: an unknown judge, never a match for a recorded one."
        ),
    )
    n: int = Field(
        ge=1, description='First-score/repeat pairs read: one per repeated score, a "can\'t tell" repeat included.'
    )
    results: int = Field(
        ge=0,
        description=(
            "The distinct results among the rounds whose kappa entered `kappa` — what the `separation` tier's floor "
            "counts, so repeating a few results many times cannot reach it. 0 when every round's kappa is undefined."
        ),
    )
    n_cannot_tell: int = Field(
        ge=0,
        description=(
            "Pairs whose repeat answered it could not tell on a dimension the judge had scored. Counted in `n`, "
            "`results` and as disagreements in `exact_agreement`, and read in both kappas as a category of its own, "
            "maximally far from every score — deliberately strict: one decline costs what a 1 against a 5 does, so "
            "a declining judge can be under-credited, never over-credited."
        ),
    )
    rounds: list[str] = Field(
        min_length=1,
        description=(
            "The repeat rounds among the pairs, sorted: `repeat 1` is each result's first repeat of the "
            "dimension, `repeat 2` its second. Each round is a rater, so the kappas pool per round, weighted by "
            "the results each round measured (each result weighing 1, split across the rounds that repeated it), as "
            "calibration pools per person."
        ),
    )
    exact_agreement: float = Field(
        ge=0.0,
        le=1.0,
        description='The share of pairs where the repeat gave the same score; a "can\'t tell" never does.',
    )
    one_verdict: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description=(
            "Whether, for every round, one side gave every pair one score: the kappas are then 0 or undefined whatever "
            "the two agreed on. Left out while False."
        ),
    )
    kappa: float | None = Field(
        description="Cohen's kappa per round, pooled by result; None when every round's is undefined."
    )
    weighted_kappa: float | None = Field(
        description="Quadratic-weighted kappa per round, pooled as `kappa` is. None on pass/fail, and when undefined."
    )
    agreement_interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "The confidence bounds on the figure the `separation` tier reads, as `DimensionAgreement.agreement_interval`."
        ),
    )


class UnrepeatedScore(EvalDocumentModel):
    """A repeated score with no pair to read, and why."""

    result_id: str = Field(min_length=1, description="The result whose score was repeated.")
    rubric_dim: str = Field(min_length=1, description="The dimension.")
    round: str = Field(min_length=1, description="Which repeat of the dimension it was, as `rounds` names it.")
    reason: UnrepeatedReason


class JudgeSelfAgreement(EvalDocumentModel):
    """Every repeated score read, paired with the first score where it can be, and agreement per dimension and judge."""

    repeats_read: int = Field(default=0, ge=0, description="Every repeated score read: the pairs plus the unpaired.")
    dimensions: list[SelfAgreementDimension] = Field(
        default_factory=list,
        description=(
            "One per (dimension, scale, judge, judge config) with at least one pair, ordered by those four. Empty "
            "when nothing was repeated — the judge's consistency is then unmeasured, which is a state, not a zero."
        ),
    )
    unpaired: list[UnrepeatedScore] = Field(
        default_factory=list, description="Repeated scores that could not be paired, in the order they were read."
    )


def judge_self_agreement(results: Iterable[ResultView]) -> JudgeSelfAgreement:
    """Pair each repeated score with the first score it repeated, and read agreement the way calibration does.

    The pair is the one the repeat recorded (:class:`~threetears.evals.schema.models.RepeatedScore`),
    so a re-judge that later rewrote the result's score does not split it. The repeat stands where the
    person stands in :func:`judge_agreement` and each round of repeats is a rater, so the figures are the
    same statistic over the same pooling, and the two tiers they decide compare.

    A "can't tell" repeat is paired, as a disagreement (see :class:`SelfAgreementDimension`). Its judge is
    checked by config only — it carries no score, so no served model to compare.

    **Stated limit.** Only a dimension the result holds a SCORE on is repeated, so the reverse flip — "can't
    tell" first, a score on repeat — is never observed. (Rounds pool by result, so repeating a few results many
    times weighs those few results and no more.)

    :param results: The results whose repeats to read.
    :return: The agreement per (dimension, scale, judge, judge config), and the repeated scores that could not be
        paired.
    """
    return self_agreement_of_repeats((result.id, result.judge_repeats) for result in results)


def self_agreement_of_repeats(repeats: Iterable[tuple[str, Sequence[RepeatView]]]) -> JudgeSelfAgreement:
    """:func:`judge_self_agreement` over repeats held apart from any stored result, each beside the result it repeats.

    The one reading, for repeats that were never written to a result — a judge temperature comparison's answers at
    one setting, paired against that setting's first answer (#633) — so they are read by the same code.

    :param repeats: ``(result id, its repeats, oldest first)`` per result.
    :return: As :func:`judge_self_agreement`.
    """
    groups: dict[JudgeKey, list[_Pair]] = {}
    unpaired: list[UnrepeatedScore] = []
    read = 0
    for result_id, judge_repeats in repeats:
        rounds: dict[str, int] = {}
        for repeat in judge_repeats:
            for entry in repeat.scores:
                read += 1
                rounds[entry.dim] = rounds.get(entry.dim, 0) + 1
                round_name = f"repeat {rounds[entry.dim]}"
                reason: UnrepeatedReason | None = None
                if entry.repeat is None and entry.cannot_tell is None:
                    reason = "repeat_failed"
                elif entry.repeat is not None and entry.repeat.served_model != entry.first_served_model:
                    reason = "judge_changed"
                elif repeat.judge_config_ids.get(entry.dim) != entry.first_judge_config_id:
                    reason = "config_changed"
                elif entry.repeat is not None and entry.repeat.judge_temperature != entry.first_judge_temperature:
                    reason = "temperature_changed"
                elif entry.repeat is not None and entry.repeat.judge_sent_settings != entry.first_judge_sent_settings:
                    reason = "settings_changed"
                if reason is not None:
                    unpaired.append(
                        UnrepeatedScore(result_id=result_id, rubric_dim=entry.dim, round=round_name, reason=reason)
                    )
                    continue
                key = JudgeKey(
                    entry.dim,
                    entry.scale,
                    entry.first_served_model,
                    entry.first_judge_config_id,
                    entry.first_judge_temperature,
                    sent_settings_key(entry.first_judge_sent_settings),
                )
                again = entry.repeat.score if entry.repeat is not None else None
                groups.setdefault(key, []).append(_Pair(entry.first_score, again, round_name, result_id))
    dimensions = []
    for key in sorted(groups, key=judge_sort_key):
        numbers = _agreement_numbers(key.scale, groups[key])
        dimensions.append(
            SelfAgreementDimension(
                rubric_dim=key.rubric_dim,
                scale=key.scale,
                judge_model=key.judge_model,
                judge_config_id=key.judge_config_id,
                judge_temperature=key.judge_temperature,
                judge_sent_settings=sent_settings_from_key(key.judge_sent_settings),
                n=numbers.n,
                results=numbers.results,
                n_cannot_tell=numbers.cannot_tell,
                rounds=numbers.raters,
                exact_agreement=numbers.exact_agreement,
                one_verdict=numbers.one_verdict,
                kappa=numbers.kappa,
                weighted_kappa=numbers.weighted_kappa,
                agreement_interval=numbers.interval,
            )
        )
    return JudgeSelfAgreement(repeats_read=read, dimensions=dimensions, unpaired=unpaired)


# ---------------------------------------------------------------------------
# The judge against a second judge
# ---------------------------------------------------------------------------

#: Why a second judge's score has no pair to be read in: its call failed — an infrastructure fault, which says
#: nothing about either judge. (A second judge answering "can't tell" IS paired, as a disagreement.)
UnpairedSecondReason = Literal["second_failed"]

#: What an undefined kappa means, stated wherever one is: never a zero, never perfect agreement.
KAPPA_UNDEFINED_ONE_SCORE = (
    "undefined: every pair carries one and the same score on both sides, so chance alone predicts no disagreement "
    "and kappa's denominator is zero — this is not perfect agreement, and it is not zero"
)


class InterJudgeDimension(EvalDocumentModel):
    """How a second judge's scores on one dimension agreed with the run's judge's scores of the same evidence."""

    rubric_dim: str = Field(min_length=1, description="The judged dimension.")
    scale: RubricScale = Field(description="The scale both judges scored it on.")
    judge_model: str | None = Field(
        description="The model that served the first scores, as the provider named it; None when it named none."
    )
    judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked for the first scores, or a ``builtin:`` id = the built-in prompt, "
            "by its wording."
            " None = no judge identity was recorded (a score made outside a judge phase): an unknown judge, never "
            "the same as a recorded one."
        ),
    )
    judge_temperature: JudgeTemperature | None = Field(
        default=None,
        description="The temperature the first scores were sent at; None = scores made outside a judge phase.",
    )
    judge_sent_settings: ClientRequestSettings | None = Field(
        default=None,
        description=(
            "The request settings the first scores' calls were sent with, as each first score recorded them (``RubricScore.judge_sent_settings``); "
            "None = unverified, the client not reporting them: an unknown judge, never a match for a recorded one."
        ),
    )
    second_model: str = Field(min_length=1, description="The model the second judge was asked as.")
    second_judge_config_id: str | None = Field(
        description=(
            "The versioned JudgeConfig that asked the second judge, or a ``builtin:`` id = the built-in prompt, by "
            "its wording."
            " None = no judge identity was recorded (a score made outside a judge phase): an unknown judge, never "
            "the same as a recorded one."
        ),
    )
    second_temperature: float | None = Field(
        description="The temperature the second judge was requested at; None = what each dimension's prompt asks for."
    )
    second_sent_settings: list[ClientRequestSettings] | None = Field(
        default=None,
        description=(
            "The request settings the second judge's calls were sent with, read over its pass's scores "
            "(``sent_settings_level``): every distinct value, in canonical order. Part of the second judge's identity "
            "beside what it was asked, so a pass sent otherwise is another second judge. None = unverified: some score "
            "of the pass did not report what it was sent with, or none scored."
        ),
    )
    second_served_models: list[str] = Field(
        default_factory=list,
        description="The models the second judge's responses named as having answered, sorted; empty when none named one.",
    )
    n: int = Field(ge=1, description='Pairs read: one per second score, a "can\'t tell" answer included.')
    results: int = Field(
        ge=0, description="The distinct results among the passes whose kappa entered `kappa`. 0 when it is undefined."
    )
    n_cannot_tell: int = Field(
        ge=0,
        description=(
            "Pairs where the second judge answered it could not tell on a dimension the first scored. Counted in `n` "
            "and as disagreements, and read in `kappa` as a category of its own, maximally far from every score."
        ),
    )
    passes: list[str] = Field(
        min_length=1,
        description=(
            "The second-judge passes among the pairs, by id, sorted. Each pass is a rater: the kappas pool per pass, "
            "weighted by the results each measured, as calibration pools per person."
        ),
    )
    exact_agreement: float = Field(
        ge=0.0, le=1.0, description="The share of pairs where the two judges gave the same score."
    )
    kappa_weighting: Literal["quadratic", "none"] = Field(
        description="How `kappa` weighs a disagreement: quadratic on a 1-5 dimension, unweighted on pass/fail."
    )
    kappa: float | None = Field(
        description=(
            "Cohen's kappa between the two judges — quadratic-weighted on 1-5, unweighted on pass/fail — per pass, "
            "pooled by result. None when it is undefined, and `kappa_undefined` says why: never read as 0."
        ),
    )
    kappa_undefined: str | None = Field(
        default=None, description="Why `kappa` is undefined, when it is; None when it is defined."
    )
    agreement_interval: tuple[float, float] | None = Field(
        default=None,
        description=(
            "Confidence bounds on `kappa` over its distinct results — a one-sided 95% lower and 97.5% upper bound, "
            "the bounds the evidence tiers are decided on (`agreement_interval`). None when `kappa` is undefined or "
            "rests on fewer than two results. The point figure is never the finding; these bounds are."
        ),
    )


class UnpairedSecondScore(EvalDocumentModel):
    """A second judge's score with no pair to read, and why."""

    result_id: str = Field(min_length=1, description="The result asked about.")
    rubric_dim: str = Field(min_length=1, description="The dimension.")
    pass_id: str = Field(min_length=1, description="The pass that asked.")
    reason: UnpairedSecondReason


class InterJudgeAgreement(EvalDocumentModel):
    """Every second-judge score read, paired with the run's judge's where it can be, and agreement per dimension."""

    scores_read: int = Field(default=0, ge=0, description="Every second-judge score read: the pairs plus the unpaired.")
    dimensions: list[InterJudgeDimension] = Field(
        default_factory=list,
        description=(
            "One per (dimension, scale, first judge, second judge) with at least one pair, ordered by those. Empty "
            "when no second judge was asked: agreement between judges is then unmeasured, which is a state, not a zero."
        ),
    )
    unpaired: list[UnpairedSecondScore] = Field(
        default_factory=list, description="Second-judge scores that could not be paired, in the order they were read."
    )


#: One second-judge reading's group: the first judge (:class:`JudgeKey`), and the second as it was asked (its model,
#: the config that asked it on the dimension, its requested temperature) and as it was sent (its pass's
#: :func:`sent_settings_level`).
SecondJudgeGroup = tuple[JudgeKey, str, str | None, float | None, tuple[str, ...] | None]


def second_judge_group(first: JudgeKey, judging: SecondJudgingView, dim: str) -> SecondJudgeGroup:
    """The group one second-judge pair is read in: the first judge, and the second as asked and as sent.

    The second judge is named by what it was sent as well as what it was asked, as the first is: two passes asked
    alike and sent differently are two second judges. What it was sent is read over the pass's own scores
    (:func:`sent_settings_level`), the reading the campaign bundle names a pass's judge by, so a drift reading the
    bundle links to a judge level is grouped as that level.

    :param first: The first judge of the pair.
    :param judging: The pass the second answer belongs to.
    :param dim: The dimension asked.
    :return: The group.
    """
    return (
        first,
        judging.judge.model,
        judging.judge_config_ids.get(dim),
        judging.judge.temperature,
        sent_settings_level(entry.second for entry in judging.scores),
    )


def second_judge_group_sort_key(key: SecondJudgeGroup) -> tuple[str, ...]:
    """The order second-judge groups are listed in: the first judge's, then the second as asked, then as sent.

    :param key: The group.
    :return: A sort key.
    """
    first, model, config_id, temperature, sent = key
    return (
        *judge_sort_key(first),
        model,
        config_id or "",
        "" if temperature is None else str(temperature),
        *(sent or ()),
    )


def inter_judge_agreement(results: Iterable[ResultView], *, pass_id: str | None = None) -> InterJudgeAgreement:
    """Pair each second judge's score with the first score it answers, and read agreement the way calibration does.

    The pair is the one the pass recorded (:class:`~threetears.evals.schema.models.SecondJudgeScore`), so a
    re-judge that later rewrote the result's score does not split it. The second judge stands where the person stands
    in :func:`judge_agreement`, each pass a rater, so the figures are the same statistic over the same pooling
    (:func:`_agreement_numbers`). The figure is quadratic-weighted kappa on 1-5 and unweighted kappa on pass/fail; an
    undefined one is stated as undefined, with why.

    :param results: The results whose second-judge scores to read.
    :param pass_id: Read only this pass's pairs; ``None`` for every pass.
    :return: The agreement per (dimension, scale, first judge, second judge), and the scores that could not be paired.
    """
    tally = InterJudgeTally(pass_id=pass_id)
    for result in results:
        tally.add(result)
    return tally.agreement()


class InterJudgeTally:
    """:func:`inter_judge_agreement` read one result at a time, for a reader that walks results it does not hold.

    Each result's second-judge pairs are kept as the scalars the agreement figures need (each pair's two scores, its
    pass and its result's id), never the result: kappa and its interval are read over every pair at once, so what
    this holds grows with the pairs, never with the results' volume.
    """

    def __init__(self, *, pass_id: str | None = None) -> None:
        """Start a tally reading every pass's pairs, or only ``pass_id``'s.

        :param pass_id: Read only this pass's pairs; ``None`` for every pass.
        """
        self._pass_id = pass_id
        # Each pair is appended as it is read (rows grow; the groups are formed once, in agreement()); the served
        # models are a few per group, so their set is rebuilt whole on the rare new one.
        self._pairs: list[tuple[SecondJudgeGroup, _Pair]] = []
        self._served: frozenset[tuple[SecondJudgeGroup, str]] = frozenset()
        self._unpaired: list[UnpairedSecondScore] = []
        self._read = 0

    def add(self, result: ResultView) -> None:
        """Read one result's second-judge scores.

        :param result: The result.
        """
        for judging in result.judge_seconds:
            if self._pass_id is not None and judging.pass_id != self._pass_id:
                continue
            for entry in judging.scores:
                self._read += 1
                if entry.second is None and entry.cannot_tell is None:
                    self._unpaired.append(
                        UnpairedSecondScore(
                            result_id=result.id, rubric_dim=entry.dim, pass_id=judging.pass_id, reason="second_failed"
                        )
                    )
                    continue
                first = JudgeKey(
                    entry.dim,
                    entry.scale,
                    entry.first_served_model,
                    entry.first_judge_config_id,
                    entry.first_judge_temperature,
                    sent_settings_key(entry.first_judge_sent_settings),
                )
                key = second_judge_group(first, judging, entry.dim)
                second = entry.second.score if entry.second is not None else None
                self._pairs.append((key, _Pair(entry.first_score, second, judging.pass_id, result.id)))
                if entry.second is not None and entry.second.served_model is not None:
                    seen = (key, entry.second.served_model)
                    if seen not in self._served:
                        self._served = self._served | {seen}

    def agreement(self) -> InterJudgeAgreement:
        """The agreement over every result read so far.

        :return: The agreement per (dimension, scale, first judge, second judge), and the scores that could not be
            paired.
        """
        groups: dict[SecondJudgeGroup, list[_Pair]] = {}
        for group, pair in self._pairs:
            groups.setdefault(group, []).append(pair)
        served: dict[SecondJudgeGroup, set[str]] = {}
        for group, model in self._served:
            served.setdefault(group, set()).add(model)
        dimensions = []
        for key in sorted(groups, key=second_judge_group_sort_key):
            first, model, config_id, temperature, second_sent = key
            numbers = _agreement_numbers(first.scale, groups[key])
            figure = numbers.weighted_kappa if first.scale == "ordinal" else numbers.kappa
            dimensions.append(
                InterJudgeDimension(
                    rubric_dim=first.rubric_dim,
                    scale=first.scale,
                    judge_model=first.judge_model,
                    judge_config_id=first.judge_config_id,
                    judge_temperature=first.judge_temperature,
                    judge_sent_settings=sent_settings_from_key(first.judge_sent_settings),
                    second_model=model,
                    second_judge_config_id=config_id,
                    second_temperature=temperature,
                    second_sent_settings=sent_settings_from_level(second_sent),
                    second_served_models=sorted(served.get(key, set())),
                    n=numbers.n,
                    results=numbers.results,
                    n_cannot_tell=numbers.cannot_tell,
                    passes=numbers.raters,
                    exact_agreement=numbers.exact_agreement,
                    kappa_weighting="quadratic" if first.scale == "ordinal" else "none",
                    kappa=figure,
                    kappa_undefined=KAPPA_UNDEFINED_ONE_SCORE if figure is None else None,
                    agreement_interval=numbers.interval,
                )
            )
        return InterJudgeAgreement(scores_read=self._read, dimensions=dimensions, unpaired=list(self._unpaired))


# ---------------------------------------------------------------------------
# The tiers the two agreements decide
# ---------------------------------------------------------------------------


def judge_evidence_tiers(
    agreement: JudgeAgreement,
    self_agreement: JudgeSelfAgreement,
    judged: Iterable[JudgeKey],
    *,
    units: JudgeAgreement | None = None,
) -> list[JudgeEvidenceTier]:
    """Decide the evidence tier of every judge's readings on every dimension, from the two agreements.

    One entry per :class:`JudgeKey` among ``judged`` and every group either agreement read, so a judge
    nobody rated and nobody repeated is listed — its criteria at ``n=0``, its tier ``undetermined`` —
    rather than absent, which a reader would take for unjudged.

    :param agreement: The judge's agreement with people (:func:`judge_agreement`).
    :param self_agreement: The judge's agreement with itself (:func:`judge_self_agreement`).
    :param judged: Every judge a judged score was read under (:func:`judge_key`).
    :param units: Each unit dimension's judge's agreement with people on the units they labelled
        (:func:`unit_judge_agreement`), what calibrates it; None where no unit was labelled. A judge that scored one
        criterion of whole results and of units has a tier for each, each decided on its own labels.
    :return: The tiers, ordered by dimension, scale, judge and judge config.
    """
    # The two never share a key (``JudgeKey.per_unit``), so neither overwrites the other.
    calibrations = {
        judge_key_of(d): d for d in (*agreement.dimensions, *(units.dimensions if units is not None else ()))
    }
    repeats = {judge_key_of(d): d for d in self_agreement.dimensions}
    keys = {*(JudgeKey(*key) for key in judged), *calibrations, *repeats}
    tiers = []
    for key in sorted(keys, key=judge_sort_key):
        people = calibrations.get(key)
        itself = repeats.get(key)
        calibration = calibration_criterion(
            people.n if people else 0,
            people.results if people else 0,
            agreement_statistic(key.scale, people.kappa, people.weighted_kappa) if people else None,
            people.agreement_interval if people else None,
            agreed=int(round_half_even(people.n * people.exact_agreement, 0)) if people else None,
            one_verdict=people is not None and people.one_verdict,
        )
        separation = separation_criterion(
            itself.n if itself else 0,
            itself.results if itself else 0,
            agreement_statistic(key.scale, itself.kappa, itself.weighted_kappa) if itself else None,
            itself.agreement_interval if itself else None,
            agreed=int(round_half_even(itself.n * itself.exact_agreement, 0)) if itself else None,
            one_verdict=itself is not None and itself.one_verdict,
        )
        tiers.append(
            JudgeEvidenceTier(
                rubric_dim=key.rubric_dim,
                scale=key.scale,
                judge_model=key.judge_model,
                judge_config_id=key.judge_config_id,
                judge_temperature=key.judge_temperature,
                judge_sent_settings=sent_settings_from_key(key.judge_sent_settings),
                per_unit=key.per_unit,
                tier=tier_of(calibration, separation),
                calibration=calibration,
                separation=separation,
            )
        )
    return tiers


def tier_for_judges(tiers: Iterable[JudgeEvidenceTier], judges: Iterable[JudgeKey]) -> JudgedEvidenceTier:
    """The tier a reading stands on when ``judges`` served its scores: the weakest of theirs.

    Looked up by the whole :class:`JudgeKey` — dimension, scale, served model, config, temperature, sent settings and
    whether it was asked per unit — so a reading
    can only ever carry the tier measured for the very judge behind it. A cell whose scores were served by
    two judges pools two judges' readings, and the composite can bear only what the weaker can. A judge
    with no entry is ``undetermined``: nothing measured it.

    :param tiers: The tiers, from :func:`judge_evidence_tiers`.
    :param judges: The judges behind the reading's scores (:func:`judge_key`).
    :return: The tier; ``undetermined`` when no judge is named — a reading with no score behind it has no judge.
    """
    by_judge = {judge_key_of(tier): tier.tier for tier in tiers}
    found: list[JudgedEvidenceTier] = [by_judge.get(JudgeKey(*key), "undetermined") for key in set(judges)]
    return weakest_judged_tier(found) if found else "undetermined"


__all__ = [
    "DimensionAgreement",
    "SecondJudgeGroup",
    "InterJudgeAgreement",
    "InterJudgeDimension",
    "InterJudgeTally",
    "JudgeAgreement",
    "JudgeKey",
    "JudgeSelfAgreement",
    "SelfAgreementDimension",
    "KAPPA_UNDEFINED_ONE_SCORE",
    "UnpairedRating",
    "UnpairedReason",
    "UnpairedSecondReason",
    "UnpairedSecondScore",
    "UnrepeatedReason",
    "UnrepeatedScore",
    "TIER_LOWER_CONFIDENCE",
    "TIER_UPPER_CONFIDENCE",
    "agreement_interval",
    "inter_judge_agreement",
    "judge_agreement",
    "judge_evidence_tiers",
    "judge_key",
    "judge_key_of",
    "judge_self_agreement",
    "unit_judge_agreement",
    "unit_judge_keys",
    "judge_sort_key",
    "person_scores_by_result",
    "second_judge_group",
    "second_judge_group_sort_key",
    "self_agreement_of_repeats",
    "sent_settings_from_key",
    "sent_settings_from_level",
    "sent_settings_key",
    "sent_settings_level",
    "tier_for_judges",
]
