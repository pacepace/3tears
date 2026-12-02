"""Bar proposals from a baseline campaign — the one caller of the ratchet.

A behavior's bar should start where the incumbent already performs, so that shipping something
worse is a visible regression rather than a matter of opinion. :func:`propose_bars` measures the
incumbent the way every analysis does — it assembles the baseline campaign's bundle and reads its
one cell's measures — and hands each measure with a better end to
:meth:`~threetears.evals.kernel.host.bars.BarRegistry.propose`, which flags a vacuous seed and
registers nothing.

**A judged dimension is proposed on too**, as a judged bar (:attr:`~threetears.evals.kernel.host.bars.Bar.judged`):
higher is better, on the dimension's own scale (a 1–5 mean, or a pass rate on 0–1), vacuous at that scale's floor.
Its seed is read off the bundle's adjudication of a bar on the dimension, the reading its verdict will be given, since
the cell's judged summary states no interval.

**A baseline measures one configuration under one rig.** A campaign of several cells has several
incumbents, and choosing which one is the standard is the decision a proposal exists to leave to a
person, so it is refused rather than pooled: a mean across arms is the bar of no configuration
anyone ran.

**Nothing here adopts anything.** The proposals are returned; a bar reaches a registry only when
a person writes it into a host's registrations, because the registry has no mutation API.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast, get_args

from threetears.evals.analysis.bundle.assemble import assemble_context_bundle
from threetears.evals.analysis.stats import INTERVAL_LEVEL, SKEWED_INTERVAL_WITHHELD, bar_seed
from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError
from threetears.evals.kernel.host.bars import Bar, BarProposal, BarRegistrationError, BarRegistry, no_better_end
from threetears.evals.kernel.numbers import format_number, spell_share
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import SCALES, RubricScale
from threetears.evals.kernel.remedies import FIND_CAMPAIGN

if TYPE_CHECKING:
    from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
    from threetears.evals.kernel.analysis_measures import BarVerdict
    from threetears.evals.kernel.campaign import EvalCampaign
    from threetears.evals.kernel.host.eval_host import EvalHost

log = get_logger(__name__)


@dataclass(frozen=True)
class BaselineBarProposals:
    """What a baseline campaign proposes as its behavior's bars, and what it could not propose a bar on.

    :ivar campaign_id: The baseline campaign measured.
    :ivar behavior: The behavior every proposal governs — the campaign's.
    :ivar variant_key: The incumbent's variant: the baseline's one cell.
    :ivar proposals: One per measure with a better end that the host declares, in measure-name order, then one
        judged bar per judged dimension, in dimension order. Each carries ``vacuous`` and its ``reason``; nothing
        is registered.
    :ivar not_proposed: ``{reading: why}`` for every reading the cell carries that no bar could be proposed on —
        a measure undeclared by the host, directionless, or with no interval to seed from (fewer than two
        observations), and a judged dimension with no interval, or one no judged bar could be registered on
        (a host measure shares its name) or decided on (a claim reading) — and for every declared measure with a
        better end the cell carries no observation of, so each such measure gets either a proposal or a reason.
    """

    campaign_id: str
    behavior: str
    variant_key: str
    proposals: tuple[BarProposal, ...]
    not_proposed: dict[str, str] = field(default_factory=dict)

    @property
    def vacuous(self) -> tuple[BarProposal, ...]:
        """The proposals a person must not adopt as written — each nothing could fail, in one of two ways.

        Either every value the measure can take clears it (the baseline sat at the permissive end of the
        declared range), or a bar is already registered and the proposal would not tighten it, so adopting it
        would loosen the standard. Each proposal's ``reason`` says which.
        """
        return tuple(proposal for proposal in self.proposals if proposal.vacuous)


def propose_bars(
    host: EvalHost, baseline_campaign_id: str, *, scope_id: str, aspect: str | None = None
) -> BaselineBarProposals:
    """Propose a bar on every measure and judged dimension the baseline campaign's incumbent was measured on.

    Each proposal's threshold is anchored at the incumbent's mean — "no worse than today" — and moved
    toward the permissive end by the share of its measured interval that the mean's own error accounts for
    (:func:`~threetears.evals.analysis.stats.bar_seed`): ``√2 − 1`` of the permissive half-width. A bar
    is read three ways by the cell's interval (:func:`~threetears.evals.analysis.stats.interval_clears`),
    and at this seed an unchanged incumbent re-measured on as many cases is missed at the interval's
    nominal 2.5% and mostly reads undecided. Seeded at the mean itself it was missed up to 8% of the time,
    and at the interval's permissive end the bar sat so low that at three cases a candidate 1.6σ worse
    was shown to clear it about a fifth of the time.

    The interval is the one the cell's summary states, over the cell's non-faulted observations — the
    same population every bar is later adjudicated over, so a proposed bar and the verdict that will read
    it describe one set of observations. A cost or latency measure is over the turns the incumbent took
    (population ``delivered``), as its bar will be read; an incumbent none of whose calls took a turn has
    no such interval, and nothing is proposed on it. Nor is anything proposed on a measure observed fewer
    than two times: one value has no interval to account for its own error; nor on a spend or a time with under
    five cases above zero, which states none (``stats.SKEWED_INTERVAL_WITHHELD`` is the reason given).

    A judged dimension's mean and interval are its bar adjudication's on the cell — the judge's scores over the
    cell's non-faulted results, on the dimension's scale — and the same two refusals hold: none on one scored
    fewer than two times, nor on one whose scores all repeat one case.

    :param host: The host whose measures, bars and storage this reads.
    :param baseline_campaign_id: The campaign that measured the incumbent configuration.
    :param scope_id: The scope it lives in.
    :param aspect: The aspect whose incumbent is read, by label; None reads the campaign's only aspect.
    :return: The proposals, each flagged vacuous where nothing could fail it, and the measures nothing
        could be proposed on, with why.
    :raises NotFoundError: No such campaign in the scope.
    :raises RefusedInput: ``aspect`` is None and the campaign has several aspects, or it names none of them.
    :raises ValidationFailedError: The campaign measured no cell, or more than one — a baseline is one
        configuration under one rig.
    """
    campaign = host.storage.load_campaign(baseline_campaign_id, scope_id)
    if campaign is None:
        raise NotFoundError("campaign", baseline_campaign_id, remedy=FIND_CAMPAIGN)
    bundle = assemble_context_bundle(campaign, aspect=aspect, storage=host.storage, profile=host.profile)
    if len(bundle.cell_measures) != 1:
        raise ValidationFailedError(
            f"campaign {baseline_campaign_id!r} measured {len(bundle.cell_measures)} cells, and a baseline is one "
            "configuration under one rig — which of several is the incumbent is the choice a proposal leaves to a "
            "person",
            details={
                "campaign_id": baseline_campaign_id,
                "cells": [[cell.variant_key, cell.apparatus_class_id] for cell in bundle.cell_measures],
            },
            remedy="propose from a campaign of the incumbent alone",
        )
    (cell,) = bundle.cell_measures
    measures = host.profile.measures
    proposals: list[BarProposal] = []
    not_proposed: dict[str, str] = {}
    for summary in cell.measures.measures:
        descriptor = measures.get(summary.name)
        if descriptor is None:
            not_proposed[summary.name] = "this host does not declare it, so no registered bar could ever be read on it"
            continue
        if (what := no_better_end(descriptor)) is not None:
            not_proposed[summary.name] = f"it is {what}, with no better end to clear"
            continue
        if summary.mean is None:
            not_proposed[summary.name] = "it carries no mean to seed a threshold from"
            continue
        if summary.ci_low is None or summary.ci_high is None:
            not_proposed[summary.name] = (
                f"{SKEWED_INTERVAL_WITHHELD} ({summary.n_independent} cases), so nothing would account for the "
                "seed's own error"
                if summary.sem is not None
                else f"it was observed {summary.n} time(s), and a single observation has no interval to seed a "
                "threshold from — nothing would account for the seed's own error"
            )
            continue
        higher_is_better = bool(descriptor.higher_is_better)
        seed = bar_seed(summary.mean, (summary.ci_low, summary.ci_high), higher_is_better=higher_is_better)
        proposals.append(
            host.profile.bars.propose(
                behavior=campaign.behavior,
                measure=summary.name,
                observed=seed,
                measures=measures,
                rationale=(
                    f"the incumbent's measured baseline in campaign {campaign.id}: a mean of "
                    f"{format_number(summary.mean)} over {summary.n} observations of {summary.n_independent} "
                    f"cases, moved √2 − 1 of the way to the {'low' if higher_is_better else 'high'} end of its "
                    f"{spell_share(INTERVAL_LEVEL)} interval "
                    f"({format_number(summary.ci_low if higher_is_better else summary.ci_high)}) "
                    f"to {format_number(seed)}, so its own measurement error misses an unchanged incumbent only at "
                    "the interval's nominal rate"
                ),
            )
        )
    measured = {summary.name for summary in cell.measures.measures}
    for name in measures.names:
        descriptor = measures.get(name)
        if name not in measured and descriptor is not None and no_better_end(descriptor) is None:
            not_proposed[name] = (
                "the baseline's cell carries no observation of it, so there is no measurement to seed a threshold from"
            )
    judged_proposals, judged_not_proposed = _propose_on_judged(host, campaign, bundle, aspect=aspect)
    proposals.extend(judged_proposals)
    for dimension, why in judged_not_proposed.items():
        # A dimension a host measure is named after answers beside the measure, under the one name both carry.
        not_proposed[dimension] = f"{not_proposed[dimension]}; {why}" if dimension in not_proposed else why
    log.info(
        "eval.propose_bars campaign=%s scope=%s behavior=%s proposed=%d vacuous=%d not_proposed=%d",
        campaign.id,
        scope_id,
        campaign.behavior,
        len(proposals),
        sum(1 for proposal in proposals if proposal.vacuous),
        len(not_proposed),
    )
    return BaselineBarProposals(
        campaign_id=campaign.id,
        behavior=campaign.behavior,
        variant_key=cell.variant_key,
        proposals=tuple(proposals),
        not_proposed=not_proposed,
    )


#: The threshold a probe bar is registered at. Never read: a proposal reads only the probe's verdict's mean and
#: interval, which no threshold moves, and the probe never leaves :func:`_judged_verdicts`.
_PROBE_THRESHOLD = 0.0


def _propose_on_judged(
    host: EvalHost, campaign: EvalCampaign, bundle: AnalysisContextBundle, *, aspect: str | None
) -> tuple[list[BarProposal], dict[str, str]]:
    """Propose a bar on each judged dimension of the baseline's one cell, or say why none.

    A judged bar is read by the bundle's adjudication of it, so the proposal is seeded on that adjudication's reading
    of the cell: its mean and its interval, over the same results (:func:`_judged_verdicts`).

    :param host: The host whose measures, bars and storage this reads.
    :param campaign: The baseline campaign.
    :param bundle: Its assembled bundle, whose one cell is the incumbent.
    :param aspect: The aspect read, as :func:`propose_bars` was given it.
    :return: The proposals, in dimension order, and ``{dimension: why}`` for each dimension none was proposed on.
    """
    (cell,) = bundle.cell_measures
    measures = host.profile.measures
    not_proposed: dict[str, str] = {}
    candidates: list[str] = []
    for reading in cell.judged:
        try:
            # The registration a person adopting the proposal would run, so a name it refuses is never proposed.
            BarRegistry((_probe(campaign.behavior, reading.dimension),)).validate_against(measures)
        except BarRegistrationError as refused:
            not_proposed[reading.dimension] = f"a bar on it as a judged dimension could never be registered: {refused}"
            continue
        candidates.append(reading.dimension)
    verdicts = _judged_verdicts(host, campaign, bundle, candidates, aspect=aspect)
    ranges = {measure.name: measure.value_range for measure in bundle.judged_measures}
    proposals: list[BarProposal] = []
    for dimension in candidates:
        verdict = verdicts[dimension]
        if isinstance(verdict, str):
            not_proposed[dimension] = verdict
            continue
        if verdict.value is None or verdict.ci_low is None or verdict.ci_high is None:
            not_proposed[dimension] = (
                f"it was scored {verdict.n} time(s), and a single score has no interval to seed a threshold from — "
                "nothing would account for the seed's own error"
                if verdict.n < 2
                else f"its {verdict.n} scores all repeat one case, which has no spread between cases to state an "
                "interval from — nothing would account for the seed's own error"
            )
            continue
        scale = _rubric_scale(dimension, ranges.get(dimension))
        seed = bar_seed(verdict.value, (verdict.ci_low, verdict.ci_high), higher_is_better=True)
        proposals.append(
            host.profile.bars.propose(
                behavior=campaign.behavior,
                measure=dimension,
                observed=seed,
                measures=measures,
                scale=scale,
                rationale=(
                    f"the incumbent's judged baseline in campaign {campaign.id}: "
                    f"{'a pass rate' if scale == 'pass_fail' else 'a mean 1-5 score'} of "
                    f"{format_number(verdict.value)} over {verdict.n} scores of {verdict.n_independent} cases, moved "
                    f"√2 − 1 of the way to the low end of its {spell_share(INTERVAL_LEVEL)} interval "
                    f"({format_number(verdict.ci_low)}) to {format_number(seed)}, so its own measurement error misses "
                    "an unchanged incumbent only at the interval's nominal rate"
                ),
            )
        )
    return proposals, not_proposed


def _judged_verdicts(
    host: EvalHost, campaign: EvalCampaign, bundle: AnalysisContextBundle, dimensions: list[str], *, aspect: str | None
) -> dict[str, BarVerdict | str]:
    """The adjudication's verdict on the baseline's cell for each of ``dimensions``, or why it gave none.

    **Read off a bar's adjudication, never recomputed beside it.** The cell's judged summary states no interval, and
    a bar on a judged dimension is read on the one its adjudication states. A dimension a declared or registered bar
    already names was adjudicated in ``bundle``. Every other one is read by assembling the campaign once more under a
    profile that registers a bar on it (:func:`_probe`): a cell's reading does not depend on a bar's threshold, so
    that verdict states the mean and interval a bar adopted from the proposal will be read on. The probe profile is
    this call's alone, and the host's registry is untouched.

    :param host: The host whose profile and storage this reads.
    :param campaign: The baseline campaign.
    :param bundle: Its bundle under the host's own profile.
    :param dimensions: The judged dimensions to read, each one a judged bar can be registered on.
    :param aspect: The aspect read.
    :return: ``{dimension: verdict}``, or ``{dimension: why}`` where the adjudication read no value on it — a claim
        reading, which no bar is decided on, among them.
    """
    adjudicated = {adjudication.measure_id: adjudication for adjudication in bundle.bar_adjudications}
    unread = [dimension for dimension in dimensions if dimension not in adjudicated]
    if unread:
        registered = host.profile.bars
        probed = replace(
            host.profile,
            bars=BarRegistry(
                (*registered.bars, *(_probe(campaign.behavior, dimension) for dimension in unread)),
                pass_thresholds=registered.pass_thresholds,
            ),
        )
        reread = assemble_context_bundle(campaign, aspect=aspect, storage=host.storage, profile=probed)
        adjudicated.update(
            (adjudication.measure_id, adjudication)
            for adjudication in reread.bar_adjudications
            if adjudication.measure_id in unread
        )
    (cell,) = bundle.cell_measures
    verdicts: dict[str, BarVerdict | str] = {}
    for dimension in dimensions:
        adjudication = adjudicated[dimension]
        if adjudication.state != "adjudicated":
            verdicts[dimension] = adjudication.reason or f"no bar on it is adjudicated ({adjudication.state})"
            continue
        (verdicts[dimension],) = [
            verdict
            for verdict in adjudication.verdicts
            if (verdict.variant_key, verdict.apparatus_class_id) == (cell.variant_key, cell.apparatus_class_id)
        ]
    return verdicts


def _probe(behavior: str, dimension: str) -> Bar:
    """A judged bar on ``dimension``, registered only so the bundle reads the dimension as a bar on it is read."""
    return Bar(
        behavior=behavior,
        measure=dimension,
        threshold=_PROBE_THRESHOLD,
        higher_is_better=True,
        rationale="reads the incumbent's judged baseline for a proposal; never registered",
        judged=True,
    )


def _rubric_scale(dimension: str, value_range: tuple[float, float] | None) -> RubricScale:
    """The rubric scale a judged dimension's scores live on, by the range the bundle states for it.

    :raises ValueError: The range is no rubric scale's. A dimension the adjudication read as judged is answered on
        one, so this is a broken invariant, never a reading to skip.
    """
    for scale in get_args(RubricScale):
        if SCALES[scale].value_range == value_range:
            return cast("RubricScale", scale)
    raise ValueError(f"judged dimension {dimension!r} is stated on {value_range}, which is no rubric scale's range")


__all__ = ["BaselineBarProposals", "propose_bars"]
