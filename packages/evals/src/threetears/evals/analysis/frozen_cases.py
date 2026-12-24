"""Bars read on a schedule's frozen cases: every pooled result its own draw, adjudicated by the bundle's own rules.

A schedule plays one pinned case-set version on every run, so its runs answer the same questions again and again.
A campaign reads a bar on an interval clustered by case: it asks how the arm would do on *other* cases like these,
so a case is the independent draw and its repeats are not. On ten cases that interval stays wide however many runs
are pooled (a half-width of 0.16 to 0.23 on a rate near 0.8, at 1 to 20 runs), and a bar read on it catches a
15-point drop at most about one time in eight.

**A scheduled bar asks a narrower question, and that is what makes the narrower interval valid.** The estimand is
these frozen cases' rate on further runs: whether the behaviour, played on this suite, has moved. Conditional on the
cases, the randomness left is each run's own draw on each case, and the reading **assumes** those draws independent
across runs and cases. That is an assumption, not a fact: a shock to one whole run (a provider slow or degraded for
its hour, a judge drifting, contention on the rig) moves its results together, which narrows the interval below what
the data supports and raises the false-alarm rate. It bites hardest on a value bar read off the rig or the provider,
latency and cost above all, and least on a rate a deterministic check decides. So each pooled result is read as its own case (:func:`frozen_case_reading` relabels its ``test_case_id`` to
its own id), and the certified interval rules then take their unclustered form: Wilson on a rate
(:func:`~threetears.evals.analysis.stats.proportion_interval` with every case observed once), the mean interval on a
value. Its width is never narrower than the within-case spread alone gives. With case rates ``p_c`` the pooled
variance is ``p̄(1 − p̄) = mean(p_c(1 − p_c)) + var(p_c)``, the within-case spread plus a between-case term that is
never negative, so the interval is wider than a reading of the run-to-run draws alone, and never claims to know the
cases' rate better than their repeats show. What it does not cover is a case outside the suite: a verdict here says
nothing of the behaviour on other cases, which is the campaign's question, not the schedule's.

**Relabelled everywhere the bar reading counts a case.** :func:`~threetears.evals.analysis.bundle.bars.bar_adjudications`
counts cases in two places: a measure's summary, pooled by each result's ``test_case_id``
(:func:`~threetears.evals.analysis.bundle.measures.measure_collection`), and a judged dimension's interval, by each
score row's ``test_case_id``, which the projection copies from the result. The results are relabelled before the
projection, so both carry the result's id. Every rule before the relabel reads the true case: a classifier's failure
is a miss only where some result classified its case (:func:`~threetears.evals.analysis.bundle.measures.failures_as_misses`).

**Otherwise a scheduled bar is a campaign's bar.** Faulted results, a classifier's failure as a miss and latency read
under concurrency are treated as the assembly treats them, and the bars are resolved and adjudicated by
:func:`~threetears.evals.analysis.bundle.bars.bar_adjudications`, so a schedule and a campaign read one bar alike. One
arm is one cell: a schedule's window lies within one boundary, so its pinned inputs (the rig among them) did not move.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from threetears.evals.analysis.bundle.bars import bar_adjudications
from threetears.evals.analysis.bundle.cell_reads import CellKey, projected_readings, unanswered_cases
from threetears.evals.analysis.bundle.measures import failures_as_misses
from threetears.evals.analysis.contention import withhold_contended_latency
from threetears.evals.analysis.reporting import ScoreRecord, project_score_records
from threetears.evals.kernel.analysis_measures import BarAdjudication
from threetears.evals.kernel.evidence_tiers import JudgeEvidenceTier
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.kernel.scoring import CaseReading, case_readings
from threetears.evals.schema.models import EvalRun

#: The rig coordinate every arm of a window is read under: one, since no pinned input moved within it.
_WINDOW_RIG = "schedule-window"


@dataclass(frozen=True)
class FrozenCaseReading:
    """A window's results prepared for a bar, each read as its own case.

    :ivar results_by_cell: Each arm's results, keyed ``(variant_key, _WINDOW_RIG)`` in arm order, each relabelled to
        its own case.
    :ivar records: The score projection of those results, its rows carrying the same relabelled cases.
    :ivar applying: What each relabelled case was read on: everything any result of its true case was
        (:func:`~threetears.evals.kernel.scoring.case_readings`).
    :ivar projected: The same for the readings only the projection carries
        (:func:`~threetears.evals.analysis.bundle.cell_reads.projected_readings`).
    :ivar unanswered: The relabelled cases whose true case no result of the window answered
        (:func:`~threetears.evals.analysis.bundle.cell_reads.unanswered_cases`): one the model refuses in every slot.
    """

    results_by_cell: dict[CellKey, list[ResultView]]
    records: list[ScoreRecord]
    applying: Mapping[str, frozenset[CaseReading]]
    projected: Mapping[str, frozenset[str]]
    unanswered: frozenset[str]

    def adjudications(
        self, behavior: str, *, tiers: list[JudgeEvidenceTier], profile: HostProfile
    ) -> list[BarAdjudication]:
        """Every bar registered for ``behavior``, adjudicated on each arm by the bundle's own rules.

        :param behavior: The behaviour whose registered bars are read.
        :param tiers: The judges' evidence tiers, which each judged verdict carries.
        :param profile: The host whose bars and measures this reads.
        :return: One adjudication per registered bar, in :func:`bar_adjudications` order.
        """
        return bar_adjudications(
            behavior,
            None,
            self.results_by_cell,
            self.records,
            tiers=tiers,
            frontier_bar=None,
            profile=profile,
            applying=self.applying,
            projected=self.projected,
            unanswered=self.unanswered,
        )


def frozen_case_reading(
    runs: Sequence[EvalRun], results: Sequence[ResultView], *, profile: HostProfile
) -> FrozenCaseReading:
    """Prepare a window's results as the assembly prepares a campaign's, then read each as its own case.

    :param runs: The window's runs, completed, in any order.
    :param results: Their results, as stored.
    :param profile: The host whose measures say which latency is withheld.
    :return: The reading.
    """
    results_by_run: dict[str, list[ResultView]] = {
        run.id: sorted((result for result in results if result.eval_run_id == run.id), key=lambda r: r.id)
        for run in runs
    }
    # As the assembly does, before anything reads them, and on the true cases: a classifier's failure is a miss only
    # where some result classified its case.
    results_by_run = failures_as_misses(results_by_run)
    results_by_run = {
        run_id: withhold_contended_latency(members, profile.measures) for run_id, members in results_by_run.items()
    }
    every_result = [result for run in runs for result in results_by_run[run.id]]
    by_case = case_readings(every_result)
    never = unanswered_cases(every_result)
    relabelled = [result.model_copy(update={"test_case_id": result.id}) for result in every_result]
    projection = project_score_records(list(runs), relabelled, archived_run_ids=None, profile=profile)
    own = projected_readings(projection.records)
    projected: dict[str, set[str]] = {}
    for result in every_result:
        projected.setdefault(result.test_case_id, set()).update(own.get(result.id, ()))
    by_arm: dict[str, list[ResultView]] = {}
    for result in relabelled:
        by_arm.setdefault(result.variant_key, []).append(result)
    return FrozenCaseReading(
        results_by_cell={
            (variant_key, _WINDOW_RIG): sorted(members, key=lambda result: result.id)
            for variant_key, members in sorted(by_arm.items())
        },
        records=list(projection.records),
        applying={result.id: by_case[result.test_case_id] for result in every_result},
        projected={result.id: frozenset(projected[result.test_case_id]) for result in every_result},
        unanswered=frozenset(result.id for result in every_result if result.test_case_id in never),
    )


__all__ = ["FrozenCaseReading", "frozen_case_reading"]
