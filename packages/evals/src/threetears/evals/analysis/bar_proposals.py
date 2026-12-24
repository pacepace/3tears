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

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, cast, get_args

from threetears.evals.analysis.bundle.assemble import assemble_context_bundle
from threetears.evals.analysis.bundle.cell_reads import judged_rows_with_nulls
from threetears.evals.analysis.bundle.measures import measure_collection
from threetears.evals.analysis.frozen_cases import FrozenCaseReading
from threetears.evals.analysis.stats import (
    INTERVAL_LEVEL,
    bar_seed,
    interval_withheld,
    mean_interval,
    reading_mean_interval,
)
from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError
from threetears.evals.kernel.host.bars import Bar, BarProposal, BarRegistrationError, BarRegistry, no_better_end
from threetears.evals.kernel.numbers import format_number, spell_share
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import SCALES, RubricScale
from threetears.evals.kernel.remedies import FIND_CAMPAIGN

if TYPE_CHECKING:
    from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
    from threetears.evals.kernel.analysis_measures import BarVerdict, MeasureSummary
    from threetears.evals.kernel.campaign import EvalCampaign
    from threetears.evals.kernel.host.eval_host import EvalHost

log = get_logger(__name__)

#: How a rationale says what moving the seed by its own error buys, on an interval the move is calibrated for.
_NOMINAL_MISS_RATE = ", so its own measurement error misses an unchanged incumbent only at the interval's nominal rate"

#: What a seed's interval is called where it is the clustered t interval and the bar is read on a wider one.
_T_INTERVAL = f"{spell_share(INTERVAL_LEVEL)} clustered t interval over the cases"


def _widened_claim(stated_end: float) -> str:
    """What a rationale says where the seed's end is the t interval's and a bar is read on an end further out."""
    return (
        f"; the interval a bar on it is read on is widened for skew, to {format_number(stated_end)} at that "
        "end, and no miss rate is claimed for an unchanged incumbent at this seed"
    )


def _ranged_seed_interval(
    mean: float,
    sem: float | None,
    n_cases: int,
    n: int,
    stated: tuple[float, float],
    value_range: tuple[float, float] | None,
) -> tuple[float, float] | None:
    """The clustered t interval a bar on a mean on a declared range is seeded from, where the interval it states is
    the wider one such a mean takes; None where the stated interval is the one to seed from.

    A 1-to-5 score or a share that is no yes/no rate states an interval that reaches further from the nearer end of
    its range than the t interval does (``stats.reading_mean_interval``), because the t interval's flattering end
    was too near. A seed moved toward that further end sits lower: a 4.8 mean over 10 cases seeded at 4.46 where the
    t interval's end gave 4.67, and a real fall to 4.5 missed it 0.7% of the time, where it had missed 7.9%. A seed
    is a threshold, not a claim about the incumbent, so it is placed from the t interval, as a spend's is; the bar
    is still read on the wider interval. A yes/no rate's interval is its own rule's, and cases that all scored alike
    have no t interval of any width: both are seeded from what they state.

    :param mean: The cell's mean.
    :param sem: Its standard error over the cases; None where it states none.
    :param n_cases: The cases behind it.
    :param n: The observations behind it.
    :param stated: The interval the cell's reading states.
    :param value_range: The measure's declared range; None where it declares none.
    :return: The clustered t interval, clipped to the range; None where the seed keeps the stated interval.
    """
    if value_range is None or sem is None or sem <= 0.0:
        return None
    ranged = reading_mean_interval(mean, sem, n_cases, n_observations=n, value_range=value_range)
    if ranged is None or not all(
        math.isclose(end, said, rel_tol=1e-9, abs_tol=1e-12) for end, said in zip(ranged, stated, strict=True)
    ):
        return None
    return mean_interval(mean, sem, n_cases, value_range=value_range)


@dataclass(frozen=True)
class BaselineBarProposals:
    """What a baseline campaign proposes as its behavior's bars, and what it could not propose a bar on.

    :ivar campaign_id: The baseline campaign measured; None for proposals from a schedule's window.
    :ivar behavior: The behavior every proposal governs — the campaign's, or the one the schedule's bars name.
    :ivar variant_key: The incumbent's variant: the baseline's one cell.
    :ivar proposals: One per measure with a better end that the host declares, in measure-name order, then one
        judged bar per judged dimension, in dimension order. Each carries ``vacuous`` and its ``reason``; nothing
        is registered.
    :ivar not_proposed: ``{reading: why}`` for every reading the cell carries that no bar could be proposed on —
        a measure undeclared by the host, directionless, or with no interval to seed from (fewer than two
        observations), and a judged dimension with no interval, or one no judged bar could be registered on
        (a host measure shares its name) or decided on (a claim reading) — and for every declared measure with a
        better end the cell carries no observation of, so each such measure gets either a proposal or a reason.
    :ivar schedule: The schedule whose window was measured (:func:`propose_bars_on_window`); None for a campaign.
    :ivar window_run_ids: The window's runs, oldest first; empty for a campaign.
    :ivar window_size: The runs the schedule's window pools when full; 0 for a campaign.
    """

    campaign_id: str | None
    behavior: str
    variant_key: str
    proposals: tuple[BarProposal, ...]
    not_proposed: dict[str, str] = field(default_factory=dict)
    schedule: str | None = None
    window_run_ids: tuple[str, ...] = ()
    window_size: int = 0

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

    The interval is over the cell's non-faulted observations — the
    same population every bar is later adjudicated over, so a proposed bar and the verdict that will read
    it describe one set of observations. A seed is placed from the clustered t interval over the cases. That is
    not what every summary states: a spend or a time states a wider one, read on the log scale as well, whose upper
    end on a few skewed cases is many times the mean; a count's upper end reaches past the t interval's; and a
    score's or a share's reaches further from the nearer end of its range. A bar moved toward such an end is one
    fewer real falls break, so the seed keeps the t interval's end. The bar is still read on the wider
    interval, and no miss rate is claimed for an unchanged incumbent at such a seed. A yes/no rate is seeded from
    the interval it states (its own rule's), and so are cases that all read alike, which have no t interval of any
    width. A cost or latency measure is over the turns the incumbent took
    (population ``delivered``), as its bar will be read; an incumbent none of whose calls took a turn has
    no such interval, and nothing is proposed on it. Nor is anything proposed on a measure observed fewer
    than two times: one value has no interval to account for its own error; nor on a spend or a time with under
    five cases above zero, or on a measure every case of which read zero, which state none
    (``stats.interval_withheld`` is the reason given).

    A judged dimension's mean and interval are its bar adjudication's on the cell — the judge's scores over the
    cell's non-faulted results, on the dimension's scale, seeded by the same rule — and the same two refusals hold: none on one scored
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
    proposals, not_proposed = _propose_on_measures(
        host, campaign.behavior, cell.measures.measures, measured_in=f"campaign {campaign.id}"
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


def _propose_on_measures(
    host: EvalHost,
    behavior: str,
    summaries: Sequence[MeasureSummary],
    *,
    measured_in: str,
    frozen_cases: int | None = None,
) -> tuple[list[BarProposal], dict[str, str]]:
    """Propose a bar on each declared measure with a better end the incumbent's summaries seed, or say why none.

    :param host: The host whose measures and bars this reads.
    :param behavior: The behavior the proposals govern.
    :param summaries: The incumbent's measure summaries, each over its own population.
    :param measured_in: Where the incumbent was measured, as a rationale names it.
    :param frozen_cases: For a schedule's window, how many frozen cases its results answered: each result is read as
        its own case, so a summary's own case count is its results', and the rationale names the true one. None for a
        campaign.
    :return: The proposals, in summary order, and ``{measure: why}`` for each declared measure with a better end
        none was proposed on, and each summary of a measure the host does not declare or that has no better end.
    """
    measures = host.profile.measures
    proposals: list[BarProposal] = []
    not_proposed: dict[str, str] = {}
    for summary in summaries:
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
                f"{interval_withheld(summary.sem)} ({summary.n_independent} cases), so nothing would account for the "
                "seed's own error"
                if summary.sem is not None
                else f"it was observed {summary.n} time(s), and a single observation has no interval to seed a "
                "threshold from — nothing would account for the seed's own error"
            )
            continue
        higher_is_better = bool(descriptor.higher_is_better)
        stated = (summary.ci_low, summary.ci_high)
        interval, end_note, claim = stated, f"{spell_share(INTERVAL_LEVEL)} interval", _NOMINAL_MISS_RATE
        # A seed is placed from the clustered t interval, never from an interval widened for skew: a spend's or a
        # time's reaches many times the mean on few cases, a count's reaches further up, and a score's or a share's
        # reaches further from the nearer end of its range (`_ranged_seed_interval`), so a bar moved toward such an
        # end is one fewer real falls break. A yes/no rate, and cases that all read alike, keep what they state.
        t_interval: tuple[float, float] | None
        if descriptor.value_range is None:
            assert summary.sem is not None, "a summary with an interval states the standard error it was built on"
            t_interval = mean_interval(
                summary.mean, summary.sem, summary.n_independent, floor=descriptor.interval_floor
            )
            assert t_interval is not None, "a summary with an interval has two cases or more"
        else:
            t_interval = _ranged_seed_interval(
                summary.mean, summary.sem, summary.n_independent, summary.n, stated, descriptor.value_range
            )
        if t_interval is not None:
            interval, end_note = t_interval, _T_INTERVAL
            end, stated_end = (interval[0], stated[0]) if higher_is_better else (interval[1], stated[1])
            if not math.isclose(end, stated_end, rel_tol=1e-9, abs_tol=1e-12):
                claim = _widened_claim(stated_end)
        seed = bar_seed(summary.mean, interval, higher_is_better=higher_is_better)
        proposals.append(
            host.profile.bars.propose(
                behavior=behavior,
                measure=summary.name,
                observed=seed,
                measures=measures,
                rationale=(
                    f"the incumbent's measured baseline in {measured_in}: a mean of "
                    f"{format_number(summary.mean)} over {summary.n} observations of "
                    + (
                        f"{summary.n_independent} cases"
                        if frozen_cases is None
                        else f"{frozen_cases} frozen cases, each read as its own case"
                    )
                    + f", moved √2 − 1 of the way to the {'low' if higher_is_better else 'high'} end of its "
                    f"{end_note} ({format_number(interval[0] if higher_is_better else interval[1])}) "
                    f"to {format_number(seed)}{claim}"
                ),
            )
        )
    measured = {summary.name for summary in summaries}
    for name in measures.names:
        descriptor = measures.get(name)
        if name not in measured and descriptor is not None and no_better_end(descriptor) is None:
            not_proposed[name] = (
                "the baseline's cell carries no observation of it, so there is no measurement to seed a threshold from"
            )
    return proposals, not_proposed


def propose_bars_on_window(
    host: EvalHost,
    *,
    behavior: str,
    schedule: str,
    reading: FrozenCaseReading,
    window_run_ids: Sequence[str],
    window_size: int,
    frozen_cases: int,
) -> BaselineBarProposals:
    """Propose a bar on every measure and judged dimension a schedule's window measured, read on its frozen cases.

    A bar meant to gate a schedule is read on the schedule's window, each pooled result its own case
    (:mod:`~threetears.evals.analysis.frozen_cases`), so it is seeded on that same reading: :func:`bar_seed` on the
    window's interval, as :func:`propose_bars` seeds on a campaign's. Seeded on a ten-case campaign's case-clustered
    interval instead (a half-width of 0.16 to 0.23 on a rate near 0.8), a bar sits so low that the window catches a
    15-point drop only 7% to 40% of the time, by how alike the cases are; seeded on a full default window, about 80%
    of the time, missing a steady behaviour under 5% of the time (``tests/test_schedule_bars.py`` pins each by seeded
    simulation).

    Every other rule is :func:`propose_bars`': a measure's summary over the arm's non-faulted results, a judged
    dimension's reading off its bar adjudication, vacuity flagged, nothing registered, and one arm only.

    :param host: The host whose measures and bars this reads.
    :param behavior: The behavior the proposed bars are registered under: the one the schedule's bars name.
    :param schedule: The schedule's name, as each rationale names it.
    :param reading: The window's results, prepared and relabelled (:func:`~threetears.evals.analysis.frozen_cases.frozen_case_reading`).
    :param window_run_ids: The window's runs, oldest first.
    :param window_size: How many completed runs the window pools when full.
    :param frozen_cases: How many distinct cases the window's results answered, as each rationale names them.
    :return: The proposals, and every reading none could be proposed on, with why.
    :raises ValidationFailedError: The window holds no arm, or more than one: which of several is the incumbent is a
        person's choice.
    """
    if len(reading.results_by_cell) != 1:
        raise ValidationFailedError(
            f"schedule {schedule!r}'s window holds {len(reading.results_by_cell)} arms, and a bar is proposed from one "
            "configuration — which of several is the incumbent is the choice a proposal leaves to a person",
            details={"schedule": schedule, "arms": [key[0] for key in reading.results_by_cell]},
            remedy="propose from a schedule of the incumbent's arm alone, or from a campaign of it",
        )
    (((variant_key, _), members),) = reading.results_by_cell.items()
    measured_in = (
        f"schedule {schedule}'s window of {len(window_run_ids)} of {window_size} completed runs, each result read as "
        "its own case"
    )
    summaries = measure_collection(members, profile=host.profile, undeclared="scored").measures
    proposals, not_proposed = _propose_on_measures(
        host, behavior, summaries, measured_in=measured_in, frozen_cases=frozen_cases
    )
    judged_proposals, judged_not_proposed = _propose_on_window_judged(
        host, behavior, reading, measured_in=measured_in, frozen_cases=frozen_cases
    )
    proposals.extend(judged_proposals)
    for dimension, why in judged_not_proposed.items():
        not_proposed[dimension] = f"{not_proposed[dimension]}; {why}" if dimension in not_proposed else why
    log.info(
        "eval.propose_bars schedule=%s behavior=%s window=%d/%d proposed=%d vacuous=%d not_proposed=%d",
        schedule,
        behavior,
        len(window_run_ids),
        window_size,
        len(proposals),
        sum(1 for proposal in proposals if proposal.vacuous),
        len(not_proposed),
    )
    return BaselineBarProposals(
        campaign_id=None,
        behavior=behavior,
        variant_key=variant_key,
        proposals=tuple(proposals),
        not_proposed=not_proposed,
        schedule=schedule,
        window_run_ids=tuple(window_run_ids),
        window_size=window_size,
    )


def _propose_on_window_judged(
    host: EvalHost, behavior: str, reading: FrozenCaseReading, *, measured_in: str, frozen_cases: int
) -> tuple[list[BarProposal], dict[str, str]]:
    """Propose a bar on each judged dimension a window's one arm was scored on, seeded on the reading a bar on it is
    adjudicated by, or say why none.

    Read by adjudicating a probe bar on every such dimension (:func:`_probe`) under a profile of this call's alone: a
    verdict's mean and interval do not depend on its threshold.
    """
    measures = host.profile.measures
    scales: dict[str, RubricScale] = {
        dimension: record.rubric_scale
        for dimension, record in judged_rows_with_nulls(reading.records)
        if record.rubric_scale is not None
    }
    not_proposed: dict[str, str] = {}
    candidates: list[str] = []
    for dimension in sorted(scales):
        try:
            BarRegistry((_probe(behavior, dimension),)).validate_against(measures)
        except BarRegistrationError as refused:
            not_proposed[dimension] = f"a bar on it as a judged dimension could never be registered: {refused}"
            continue
        candidates.append(dimension)
    if not candidates:
        return [], not_proposed
    probed = replace(
        host.profile,
        bars=BarRegistry(
            tuple(_probe(behavior, dimension) for dimension in candidates),
            pass_thresholds=host.profile.bars.pass_thresholds,
        ),
    )
    adjudicated = {
        adjudication.measure_id: adjudication
        for adjudication in reading.adjudications(behavior, tiers=[], profile=probed)
    }
    proposals: list[BarProposal] = []
    for dimension in candidates:
        adjudication = adjudicated[dimension]
        if adjudication.state != "adjudicated":
            not_proposed[dimension] = adjudication.reason or f"no bar on it is adjudicated ({adjudication.state})"
            continue
        (verdict,) = adjudication.verdicts
        if verdict.value is None or verdict.ci_low is None or verdict.ci_high is None:
            not_proposed[dimension] = (
                f"it was scored {verdict.n} time(s), and a single score has no interval to seed a threshold from — "
                "nothing would account for the seed's own error"
            )
            continue
        scale = scales[dimension]
        seed = bar_seed(verdict.value, (verdict.ci_low, verdict.ci_high), higher_is_better=True)
        proposals.append(
            host.profile.bars.propose(
                behavior=behavior,
                measure=dimension,
                observed=seed,
                measures=measures,
                scale=scale,
                rationale=(
                    f"the incumbent's judged baseline in {measured_in}: "
                    f"{'a pass rate' if scale == 'pass_fail' else 'a mean 1-5 score'} of "
                    f"{format_number(verdict.value)} over {verdict.n} scores of {frozen_cases} frozen cases, each read as its "
                    f"own case, moved √2 − 1 of the way to the low end "
                    f"of its {spell_share(INTERVAL_LEVEL)} interval ({format_number(verdict.ci_low)}) to "
                    f"{format_number(seed)}, so its own measurement error misses an unchanged incumbent only at the "
                    "interval's nominal rate"
                ),
            )
        )
    return proposals, not_proposed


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
        stated = (verdict.ci_low, verdict.ci_high)
        # A mean score is seeded from its clustered t interval, as a measure on a range is; a pass rate from its own.
        t_interval = _ranged_seed_interval(
            verdict.value, verdict.sem, verdict.n_independent, verdict.n, stated, ranges.get(dimension)
        )
        interval, end_note, claim = stated, f"{spell_share(INTERVAL_LEVEL)} interval", _NOMINAL_MISS_RATE
        if t_interval is not None:
            interval, end_note = t_interval, _T_INTERVAL
            if not math.isclose(interval[0], stated[0], rel_tol=1e-9, abs_tol=1e-12):
                claim = _widened_claim(stated[0])
        seed = bar_seed(verdict.value, interval, higher_is_better=True)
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
                    f"√2 − 1 of the way to the low end of its {end_note} "
                    f"({format_number(interval[0])}) to {format_number(seed)}{claim}"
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


__all__ = ["BaselineBarProposals", "propose_bars", "propose_bars_on_window"]
