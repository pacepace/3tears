"""The label queue's core: which judged outputs a person should label next, ranked by how much the judges disagree.

People's labels are the scarce input to every judge's calibration, so they are spent where they separate judges: on
the outputs the judges' own readings disagree about most, not at random. This module reads that from what the store
already holds and nothing else.

**An item is one output on one criterion**: every judge score of a byte-identical output on the same criterion (one
label key, :class:`~threetears.evals.schema.LabelKey`), on any result. A label is bound to that key and pairs with
every one of those scores, so the queue shows the output once however many results hold it.

**Disagreement is the cost Cohen's kappa charges, averaged over every pair of judge readings of the item.** The
readings the store holds of one output on one criterion are paired three ways, each a pair the package already reads
as agreement: a second judge's score against the first judge's (``inter_judge_agreement``), a judge's repeat
against its first score (``judge_self_agreement``), and two results' judge scores of the byte-identical output (two
judges, or one judge twice, on one question, as a label pairs with both). Each pair costs what kappa charges it
(:func:`~threetears.evals.analysis.stats.kappa_moments`): on a 1-5 criterion the quadratic cost ``(a - b)² / 16``, so a
4 against a 5 is a near miss and a 1 against a 5 is not; on pass/fail 1 for a disagreement; and a "can't tell" 1,
maximally far from every score. An item's disagreement is the mean cost of its pairs, in ``[0, 1]``, so it reads
alike on either scale and is the per-item share of the observed disagreement every agreement figure here rests on.
An output with one reading has no pair: its disagreement is unmeasured, and it is ranked after every measured one
rather than left out, since nothing waits for a second judge.

**Ranked** most disagreement first; among equals, the item with more pairs first (the disagreement is better
evidenced); then by the item's handle, a digest that names no arm, so ties fall in no arm's order.

**Labelled items leave.** An item a person has labelled (their own label, or a model's draft they confirmed) by its
result and criterion or by its label key is not queued, and is counted by who labelled it. An agent's own rating
labels nothing here.

**What an item shows is blind**: the case material and the output as the judge read them, and the criterion as
worded now. No judge score, no arm, run, result or case id, no fingerprint. A result judged on other wording of the
criterion (a template edited since), or whose stored evidence is not the text its judge read, is left out and counted,
as a blind read leaves it out, so what a person answers is what their label is bound to.

Pure: the caller hands in the results, their criteria, their evidence and the scope's ratings.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Final, NamedTuple

from threetears.evals.analysis.blind_read import (
    EXCLUDED_NO_EVIDENCE,
    EXCLUDED_OTHER_TEXT,
    EXCLUDED_REWORDED,
)
from threetears.evals.analysis.stats import kappa_moments
from threetears.evals.schema.models import (
    RESERVED_DIM_IDS,
    SCALES,
    CalibrationRating,
    EvalResult,
    JudgeEvidence,
    LabelKey,
    LabelledBy,
    RubricDim,
    RubricScale,
    fingerprint_criterion,
    fingerprint_judged_output,
)

#: Why a judged output is not queued: its judge score carries no label key (a score made outside a judge phase), so a
#: label of it could be bound to no output.
_EXCLUDED_UNKEYED: Final = "judged with no label key"

#: The category a "can't tell" answer is read in: off the scale, maximally far from every score, as agreement reads it.
_CANNOT_TELL: Final = -1


class QueuedOutput(NamedTuple):
    """One item of the queue: the output and criterion, the result a label of it is written on, and its ranking.

    :ivar handle: The item's opaque handle: a digest of the scope and the result it is rated on, then ``/`` and the
        criterion's name. It names no arm, run, result or case.
    :ivar result_id: The result a label of it is written on: the first by id whose stored evidence is the output.
    :ivar criterion: The criterion, as worded where it is asked now.
    :ivar evidence: What the judge read, which is what the item shows.
    :ivar disagreement: The mean kappa cost over its pairs of judge readings, in ``[0, 1]``; None with no pair.
    :ivar pairs: How many pairs of judge readings it was read over.
    """

    handle: str
    result_id: str
    criterion: RubricDim
    evidence: JudgeEvidence
    disagreement: float | None
    pairs: int


class LabelPopulation(NamedTuple):
    """The queue in its order, what left it for being labelled (by who), and what was left out (by why).

    :ivar items: Every item still to label, most disagreement first.
    :ivar labelled: The items left out because a person labelled them, by who labelled each.
    :ivar excluded: The judged outputs left out, by why.
    """

    items: list[QueuedOutput]
    labelled: dict[LabelledBy, int]
    excluded: dict[str, int]


def label_handle(scope_id: str, result_id: str, dim: str) -> str:
    """The handle of the item rated on ``result_id`` under ``dim``: a digest of the scope and the result, then the dim.

    :param scope_id: The scope.
    :param result_id: The result a label of the item is written on.
    :param dim: The criterion's name.
    :return: ``<24 hex>/<dim>``.
    """
    digest = hashlib.sha256(f"label-queue|{scope_id}|{result_id}".encode()).hexdigest()[:24]
    return f"{digest}/{dim}"


def _costs(scale: RubricScale, pairs: Sequence[tuple[int, int | None]]) -> list[float]:
    """What kappa charges each pair on ``scale``: quadratic on 1-5, unweighted on pass/fail, 1 for a "can't tell"."""
    if not pairs:
        return []
    low, high = SCALES[scale].scores
    moments = kappa_moments(
        [(first, _CANNOT_TELL if other is None else other) for first, other in pairs],
        list(range(low, high + 1)),
        weights="quadratic" if scale == "ordinal" else "none",
        unordered=[_CANNOT_TELL],
    )
    return [] if moments is None else list(moments.costs)


def _readings(dim: str, scale: RubricScale, results: Sequence[EvalResult]) -> list[tuple[int, int | None]]:
    """Every pair of judge readings the results hold of one output on ``dim``: each second judge's and each repeat's
    answer beside the first score it answered, and each two results' judge scores. A failed call is no reading."""
    pairs: list[tuple[int, int | None]] = []
    scores: list[int] = []
    for result in results:
        own = result.judge_score(dim)
        if own is not None and own.scale == scale:
            scores.append(own.score)
        for judging in result.judge_seconds:
            for entry in judging.scores:
                if entry.dim != dim or entry.scale != scale or (entry.second is None and entry.cannot_tell is None):
                    continue
                pairs.append((entry.first_score, entry.second.score if entry.second is not None else None))
        for repeat in result.judge_repeats:
            for again in repeat.scores:
                if again.dim != dim or again.scale != scale or (again.repeat is None and again.cannot_tell is None):
                    continue
                pairs.append((again.first_score, again.repeat.score if again.repeat is not None else None))
    pairs.extend((a, b) for index, a in enumerate(scores) for b in scores[index + 1 :])
    return pairs


def _labelled(
    ratings: Iterable[CalibrationRating],
) -> tuple[dict[tuple[str, str], LabelledBy], dict[LabelKey, LabelledBy]]:
    """Who labelled what, by result and dimension and by label key; where both labelled it, a person's own label
    is the one named."""
    by_result: dict[tuple[str, str], LabelledBy] = {}
    by_key: dict[LabelKey, LabelledBy] = {}
    for rating in ratings:
        who = rating.labelled_by
        if who == "agent":
            continue
        place = (rating.result_id, rating.rubric_dim)
        if by_result.get(place) != "person":
            by_result[place] = who
        key = rating.label_key
        if key is not None and by_key.get(key) != "person":
            by_key[key] = who
    return by_result, by_key


def label_population(
    results: Iterable[EvalResult],
    criteria_of: Callable[[EvalResult], Mapping[str, RubricDim]],
    evidence: Mapping[str, JudgeEvidence],
    ratings: Iterable[CalibrationRating],
    *,
    scope_id: str,
) -> LabelPopulation:
    """The judged outputs still to label, most disagreement first, and what left the queue or was left out of it.

    :param results: The results to queue the judged outputs of.
    :param criteria_of: The criteria asked of a result, by name, as worded where it is asked now (its run's template,
        else the scope's catalogue); a dimension it does not name is not queued.
    :param evidence: What each result's judge read, by result id; a result with none is not shown.
    :param ratings: The scope's ratings: a person's label (or a confirmed draft) of an item takes it out of the queue.
    :param scope_id: The scope, which each handle digests.
    :return: The queue, its labelled counts and its exclusions.
    """
    groups: dict[LabelKey, list[EvalResult]] = {}
    asked: dict[LabelKey, RubricDim] = {}
    excluded: dict[str, int] = {}
    for result in results:
        criteria = criteria_of(result)
        for score in result.rubric_scores:
            criterion = criteria.get(score.dim)
            if score.dim in RESERVED_DIM_IDS or criterion is None:
                continue
            key = score.label_key
            if key is None:
                excluded[_EXCLUDED_UNKEYED] = excluded.get(_EXCLUDED_UNKEYED, 0) + 1
                continue
            if criterion.scale != score.scale or key.criterion_fingerprint != fingerprint_criterion(criterion):
                excluded[EXCLUDED_REWORDED] = excluded.get(EXCLUDED_REWORDED, 0) + 1
                continue
            groups.setdefault(key, []).append(result)
            asked.setdefault(key, criterion)
    by_result, by_key = _labelled(ratings)
    labelled: dict[LabelledBy, int] = {}
    measured: list[QueuedOutput] = []
    unmeasured: list[QueuedOutput] = []
    for key, held in groups.items():
        criterion = asked[key]
        ordered = sorted(held, key=lambda result: result.id)
        who = by_key.get(key) or next(
            (by_result[(result.id, criterion.name)] for result in ordered if (result.id, criterion.name) in by_result),
            None,
        )
        if who is not None:
            labelled[who] = labelled.get(who, 0) + 1
            continue
        shown = next(
            (
                result
                for result in ordered
                if result.id in evidence and fingerprint_judged_output(evidence[result.id]) == key.output_fingerprint
            ),
            None,
        )
        if shown is None:
            reason = EXCLUDED_OTHER_TEXT if any(result.id in evidence for result in ordered) else EXCLUDED_NO_EVIDENCE
            excluded[reason] = excluded.get(reason, 0) + 1
            continue
        costs = _costs(criterion.scale, _readings(criterion.name, criterion.scale, ordered))
        item = QueuedOutput(
            handle=label_handle(scope_id, shown.id, criterion.name),
            result_id=shown.id,
            criterion=criterion,
            evidence=evidence[shown.id],
            disagreement=sum(costs) / len(costs) if costs else None,
            pairs=len(costs),
        )
        (measured if costs else unmeasured).append(item)
    measured.sort(key=lambda item: (-(item.disagreement or 0.0), -item.pairs, item.handle))
    unmeasured.sort(key=lambda item: item.handle)
    return LabelPopulation(items=[*measured, *unmeasured], labelled=labelled, excluded=excluded)


__all__ = ["LabelPopulation", "QueuedOutput", "label_handle", "label_population"]
