"""Which ``EvalResult`` attributes each reader family reads, measured and pinned.

The compact per-result reading (``ResultReading``) carries exactly the attributes the readers access. This file
measures that set: each reader family runs over the oracle's campaigns with every result it reads served through
the access recorder (:mod:`~packages.evals.tests.result_access_recorder`), and the attribute paths it read are
compared with the family's pinned set (:data:`PINNED`), less what that campaign leaves unread (:data:`UNREAD`).

- **bundle:** ``assemble_context_bundle`` (through ``assemble_campaign_bundle``, every aspect) and ``report_read``
  code-only, in every form with both trial details;
- **aggregates:** ``pivot``, ``history``, ``frontier``, ``program_budget``, ``orphaned_runs``, ``comparison_sets``,
  and the regression watch's ``scope_history`` and judged tiers (checked on a step that regressed, so the tiers are
  read), in pieces (:data:`AGGREGATE_PIECES`), each held to a pin of its own (:data:`PIECE_LEAVES`);
- **planning:** ``detectable_effects``, which reads its history through ``planning_readings``.

The campaigns: the production-shaped corpus at ``scale=1`` and its two-aspect variant, the toy host's corpus campaign,
the courier's planner bake-off (read back from the oracle's capture), and two built here. The **enriched** campaign is
the corpus at four cases a run with every record list filled (re-judges, repeats, second judgings, background
deliveries, preconditions, world events, simulator usage, latency) and every run's asked request settings equal to
those sent, so each reader's walk over those items, and the settings tally's equal branch, runs. The **regressed**
campaign is the corpus with one regressed step added, on which the regression watch reads its judged tiers.

**A red names the attribute and where it was read.** A family reading an attribute outside its pinned set means the
reading must add it, deliberately; a pinned attribute no campaign reads any more means the reading carries one it
need not. Either way the pin moves with the reading, never alone.

**Judge prose is pinned by where it is read** (:data:`PROSE_SITES`): a score's reasoning, the judge's top-level
reasoning and the judge's "cannot tell" notes, each as a read of its text or as a truth test (``bool(...)``), at
``module function``. A read at a site not pinned fails. The bundle's trials section reads prose only of the trials
the bundle lists.

**One test per family and campaign**, since a recorded read of a production-shaped campaign is minutes of work, and
the recorder pays for a frame read on every attribute read. The bundle family is read in parts (:data:`BUNDLE_PARTS`),
one test each: the aspects' bundles with the campaign's frame, and each page. Each page assembles the bundle it
renders, so each part reads the family's whole pinned set, and is held to it alone; the parts run side by side.

**The recorder changes nothing a reader computes**: every family's output under the recorder is compared, byte for
byte, with the same calls' output without it.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threetears.evals.analysis.report.blocks import TrialDetail
from threetears.evals.analysis.report.serialize import ReportFormat

import pytest

from threetears.evals.analysis import comparison_sets, orphaned_runs, program_budget
from threetears.evals.analysis import service as analysis_service
from threetears.evals.analysis.reporting import METRIC_COMPOSITE, METRIC_OUTCOME, METRIC_TRANSCRIPT
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel.host import EvalHost
from threetears.evals.ops import report_read
from threetears.evals.ops.lenses import detectable_effects, scope_frontier, scope_history, scope_pivot
from threetears.evals.ops.regressions import RegressionAlert, RegressionWatch
from threetears.evals.run.reads import list_runs
from threetears.evals.schema.world_events import WorldEvent
from threetears.evals.schema.models import (
    TRANSCRIPT_DIM_ID,
    AsyncDelivery,
    ClaimRegrade,
    ClaimRegradePrior,
    ClaimRescore,
    ClientRequestSettings,
    EvalResult,
    EvalRun,
    JudgeRepeat,
    JudgeRescore,
    LatencyMetrics,
    PreconditionOutcome,
    RepeatedScore,
    RubricScore,
    SecondJudge,
    SecondJudgeScore,
    SecondJudging,
)
from packages.evals.tests.factories import make_eval_result, memory_storage
from packages.evals.tests.fixtures.courierhost import COURIER_SCOPE, COURIER_TEMPLATE_ID, courier_cases
from packages.evals.tests.fixtures.toyhost.run import toyhost_template
from packages.evals.tests.hot_path_support import (
    ARM_MODELS,
    CASES_PER_RUN,
    HOT_PATH_SCOPE,
    K_RUNS,
    campaign_id_of,
    courierhost_from,
    hot_path_corpus,
)
from packages.evals.tests.ops_support import TOYHOST_SCOPE, ops_fixture
from packages.evals.tests.result_access_recorder import ResultAccess, recording, recording_results

#: The instant every code-only page is assembled at (the oracle's).
REPORT_NOW = "2026-10-30T09:00:00+00:00"

#: The courier's campaign as the oracle captured it: a run mints its ids, so it is read back from the capture.
COURIER_CAPTURE = Path(__file__).parent / "fixtures" / "hot_path_oracle" / "inputs" / "courierhost.json"

#: The pages a report is read as, ``(format, trials)``. A page reads nothing of a result that its bundle's assembly
#: did not (every form and both trial details were measured to read the same set over the scaled campaign), so two
#: pages cover ``report_read``'s own path at a fraction of the cost.
PAGES: tuple[tuple[ReportFormat, TrialDetail], ...] = (("markdown", "all"), ("json", "table"))

#: The scope of the campaign built for the regression watch: the scaled corpus with one regressed step added.
REGRESSED_SCOPE = "hot-path-regressed"

#: The scope of the campaign whose results carry every record list the production-shaped corpus leaves empty.
ENRICHED_SCOPE = "hot-path-enriched"

#: The cases each run of the enriched campaign measures: small, since what it adds is fields, not rows.
ENRICHED_CASES = 4

#: What the enriched campaign's simulated user was asked to send, and sent.
SIMULATOR_SENT = ClientRequestSettings(max_tokens=2048, reasoning_effort=None, reasoning_max_tokens=None)

#: The measures the history and the regression watch are read on: every one the history series (the composite, both
#: judged axes, spend and latency).
MEASURES = (METRIC_COMPOSITE, METRIC_TRANSCRIPT, METRIC_OUTCOME, "cost_usd", "total_ms")

#: The pivot's measures: every metric it accepts (it pivots no latency).
PIVOT_MEASURES = (METRIC_COMPOSITE, METRIC_TRANSCRIPT, METRIC_OUTCOME, "goal_state", "cost_usd", "score")


@dataclass(frozen=True)
class Campaign:
    """One campaign a family is read over: its host, its id and scope, and the launch its planning block plans."""

    host: EvalHost
    campaign_id: str
    scope_id: str
    template_id: str
    n_cases: int
    k_runs: int
    n_arms: int


@functools.cache
def campaign(name: str) -> Campaign:
    """The campaign ``name``, built or loaded once per process."""
    if name in ("scaled", "scaled_two_aspects"):
        corpus = hot_path_corpus(scale=1, two_aspects=name == "scaled_two_aspects")
        return Campaign(
            corpus.host,
            corpus.campaign.id,
            HOT_PATH_SCOPE,
            corpus.template_ids[0],
            CASES_PER_RUN,
            K_RUNS,
            len(ARM_MODELS),
        )
    if name == "regressed":
        corpus = hot_path_corpus(scale=1, scope_id=REGRESSED_SCOPE)
        add_a_regressed_step(corpus.host, REGRESSED_SCOPE)
        return Campaign(
            corpus.host,
            corpus.campaign.id,
            REGRESSED_SCOPE,
            corpus.template_ids[0],
            CASES_PER_RUN,
            K_RUNS,
            len(ARM_MODELS),
        )
    if name == "enriched":
        corpus = hot_path_corpus(scale=1, scope_id=ENRICHED_SCOPE, cases_per_run=ENRICHED_CASES)
        enrich(corpus.host, ENRICHED_SCOPE)
        return Campaign(
            corpus.host,
            corpus.campaign.id,
            ENRICHED_SCOPE,
            corpus.template_ids[0],
            ENRICHED_CASES,
            K_RUNS,
            len(ARM_MODELS),
        )
    if name == "toyhost":
        fixture = ops_fixture()
        return Campaign(fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE, toyhost_template().id, 12, 3, 2)
    if name == "courierhost":
        documents: list[dict[str, Any]] = json.loads(COURIER_CAPTURE.read_text())
        return Campaign(
            courierhost_from(documents),
            campaign_id_of(documents),
            COURIER_SCOPE,
            COURIER_TEMPLATE_ID,
            len(courier_cases()),
            2,
            2,
        )
    raise KeyError(name)


CAMPAIGNS = ("scaled", "scaled_two_aspects", "toyhost", "courierhost", "enriched")


def enrich(host: EvalHost, scope_id: str) -> None:
    """Give every result of the scope each record list the production-shaped corpus leaves empty, and every run the
    request settings it asked for, so each reader's walk over those records runs.

    Each run asks its judge for exactly what its scores say was sent, and its simulated user for
    :data:`SIMULATOR_SENT`, which a simulator usage row reports sending: the settings tally's equal branch. Each
    result gains its latency, a precondition, a world event and two background deliveries (one delivered, one
    failed and substituted), and every fourth is marked read under concurrency (its latency withheld). Each judged
    result also gains a re-judge, a repeat of every score under the result's own judge configs (so each pairs with
    its first answer), a repeat round that did not answer (a can't-tell or an error, alternately), and a second
    judge's pass, and a claims re-judge and a re-grade of its claim criteria under a later definition.
    """
    storage = host.storage
    for run in list_runs(host, scope_id):
        results = storage.query_eval_results_by_run(run.id, scope_id)
        sent = next((score.judge_sent_settings for result in results for score in result.judge_scores()), None)
        storage.save_eval_run(
            run.model_copy(update={"judge_asked_settings": sent, "simulator_asked_settings": SIMULATOR_SENT})
        )
        for index, result in enumerate(results):
            storage.save_eval_result(result.model_copy(update=_enriched(result, index)))


def _enriched(result: EvalResult, index: int) -> dict[str, Any]:
    """The fields :func:`enrich` gives ``result``, the ``index``-th of its run."""
    judge_row = next(row for row in result.usage if row.role == "judge")
    simulator_row = judge_row.model_copy(
        update={"role": "simulator", "model": "simulator-model", "sent_settings": [SIMULATOR_SENT]}
    )
    fields: dict[str, Any] = {
        "usage": [*result.usage, simulator_row],
        # Every fourth result was read while other cells ran beside it, so its latency is withheld (contention).
        "covariates": {**result.covariates, "execution_mode": "concurrent"} if index % 4 == 0 else result.covariates,
        "latency": LatencyMetrics(
            total_ms=4_000.0 + index, llm_ms=3_000.0, tool_ms=400.0, async_wait_ms=200.0, judge_ms=300.0
        ),
        "precondition_outcomes": [
            PreconditionOutcome(expression="state.ticket.status == 'open'", presumes="an open ticket", held=True)
        ],
        "world_events": [
            WorldEvent(
                kind="event",
                dimension="payment_hold",
                condition="refund_posted",
                caused_by="world",
                event="posting-hold",
                turn=2,
            )
        ],
        "async_deliveries": [
            AsyncDelivery(
                tool="lookup_order",
                status="delivered",
                model="scout-model",
                served_model="scout-model-2026-08",
                acknowledged_turn=1,
                delivered_turn=2,
                elapsed_ms=900.0 + index,
                delivered_items=3,
                substituted=False,
                input_tokens=1_200,
                output_tokens=300,
                llm_calls=1,
                cost_usd=0.002,
                price_source="provider",
            ),
            AsyncDelivery(
                tool="issue_refund", status="failed", elapsed_ms=150.0, error="the refund API refused", substituted=True
            ),
        ],
    }
    scores = result.judge_scores()
    if not scores:
        return fields
    first = scores[0]
    fields["judge_rescores"] = [
        JudgeRescore(
            dims=[first.dim],
            prior_judge_error="the judge's reply did not parse as the scoring schema",
            scores={first.dim: first.score},
            judge_model="judge-model",
            usage=[judge_row],
            cost_usd=0.004,
        )
    ]
    fields["claim_rescores"] = [
        ClaimRescore(
            criteria=["enriched.claims"],
            prior={"enriched.claims": "cost_cap"},
            judge_model="judge-model",
            usage=[judge_row],
            cost_usd=0.003,
        )
    ]
    fields["claim_regrades"] = [
        ClaimRegrade(
            criteria=["enriched.claims"],
            prior={"enriched.claims": ClaimRegradePrior(fingerprint=None, loss="cost_cap")},
            fingerprints={"enriched.claims": "e" * 64},
            judge_model="judge-model",
            usage=[judge_row],
            cost_usd=0.002,
        )
    ]
    outcome: dict[str, Any] = (
        {"cannot_tell": "the transcript ends before the refund is decided"}
        if index % 2
        else {"error": "the judge's repeat timed out"}
    )
    unanswered = RepeatedScore(
        dim=first.dim,
        scale=first.scale,
        first_score=first.score,
        first_served_model=first.served_model,
        first_judge_config_id=result.judge_config_ids.get(first.dim),
        first_judge_temperature=first.judge_temperature,
        first_judge_sent_settings=first.judge_sent_settings,
        **outcome,
    )
    fields["judge_repeats"] = [
        JudgeRepeat(
            judge_model="judge-model",
            judge_config_ids=dict(result.judge_config_ids),
            scores=[
                RepeatedScore(
                    dim=score.dim,
                    scale=score.scale,
                    first_score=score.score,
                    first_served_model=score.served_model,
                    first_judge_config_id=result.judge_config_ids.get(score.dim),
                    first_judge_temperature=score.judge_temperature,
                    first_judge_sent_settings=score.judge_sent_settings,
                    repeat=score.model_copy(update={"score": max(1, score.score - index % 2)}),
                )
                for score in scores
            ],
        ),
        JudgeRepeat(judge_model="judge-model", judge_config_ids=dict(result.judge_config_ids), scores=[unanswered]),
    ]
    fields["judge_seconds"] = [
        SecondJudging(
            pass_id="second-pass",
            judge=SecondJudge(model="second-judge-model"),
            sample_fraction=1.0,
            sample_seed=0,
            scores=[
                SecondJudgeScore(
                    dim=score.dim,
                    scale=score.scale,
                    first_score=score.score,
                    first_served_model=score.served_model,
                    first_judge_config_id=result.judge_config_ids.get(score.dim),
                    first_judge_temperature=score.judge_temperature,
                    first_judge_sent_settings=score.judge_sent_settings,
                    second=score.model_copy(
                        update={"score": min(5, score.score + index % 2), "served_model": "second-judge-model"}
                    ),
                )
                for score in scores
            ],
        )
    ]
    return fields


def add_a_regressed_step(host: EvalHost, scope_id: str) -> None:
    """Repeat the control arm's latest run once more, later, with every judged score at the scale's floor.

    No corpus the oracle reads has a step its history reads ``regressed``, and the regression watch reads its judged
    tiers only on one: this is that step, every other field of each result as the run it repeats recorded it.
    """
    storage = host.storage
    control = max(
        (run for run in list_runs(host, scope_id) if run.candidate_model == ARM_MODELS[0]),
        key=lambda run: run.created_at,
    )
    repeat = control.model_copy(update={"id": f"{control.id}--regressed", "created_at": "2026-09-03T08:00:00+00:00"})
    storage.save_eval_run(repeat)
    for result in storage.query_eval_results_by_run(control.id, scope_id):
        floored = {
            "rubric_scores": [score.model_copy(update={"score": 1}) for score in result.rubric_scores],
            "transcript_score": result.transcript_score and result.transcript_score.model_copy(update={"score": 1}),
            "outcome_score": result.outcome_score and result.outcome_score.model_copy(update={"score": 1}),
        }
        storage.save_eval_result(
            result.model_copy(
                update={"id": f"{result.id}--regressed", "eval_run_id": repeat.id, "has_trace": False, **floored}
            )
        )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _lister(host: EvalHost) -> Callable[..., list[EvalRun]]:
    return lambda scope_id, **kwargs: list_runs(host, scope_id, **kwargs)


#: The bundle family's parts, each read and checked on its own: the assembly (every aspect's bundle and the campaign's
#: frame), then each page of :data:`PAGES` as ``<format>-<trials>``.
ASSEMBLY = "assembly"
BUNDLE_PARTS = (ASSEMBLY, *(f"{form}-{trials}" for form, trials in PAGES))


def read_bundle(read: Campaign, part: str) -> list[str]:
    """One part of the bundle family: every aspect's bundle and its fingerprint then the campaign's frame
    (:data:`ASSEMBLY`), or one code-only page (``<format>-<trials>``)."""
    if part == ASSEMBLY:
        bundle = assemble_campaign_bundle(read.host, read.campaign_id, read.scope_id)
        outputs = [_json(aspect.to_dict()) + aspect.fingerprint() for aspect in bundle.aspects]
        outputs.append(_json(bundle.frame()) + bundle.fingerprint())
        return outputs
    ((form, trials),) = [(form, trials) for form, trials in PAGES if part == f"{form}-{trials}"]
    return [report_read(read.host, read.campaign_id, read.scope_id, format=form, trials=trials).body]


def regressed_steps(read: Campaign) -> list[tuple[str, str]]:
    """Each tracked measure's first run whose step into it reads ``regressed``, as ``(measure, run_id)``.

    Found off the history itself, outside any recording, so the watch below is checked where its judged tiers are read.
    """
    found = []
    for measure in MEASURES:
        history = scope_history(read.host, read.scope_id, metric=measure)
        step = next(
            (
                point.run_id
                for series in history.series
                for point in series.points
                if point.regression is not None and point.regression.label == "regressed"
            ),
            None,
        )
        if step is not None:
            found.append((measure, step))
    return found


#: The aggregates family's reads in pieces, in the family's order (:func:`read_aggregates`): a test that reads the family
#: twice over (on both read paths, or as results and as readings) compares it a piece at a time, so the pool spreads
#: the pieces and no test reads the whole family twice. The regression watch reads in :data:`WATCH_PIECE`, the only
#: piece a family read without its lenses holds.
AGGREGATE_PIECES = (
    "watch-pivots",
    "pivots",
    "more-pivots",
    "histories",
    "histories-frontiers",
    "spend-comparison-sets",
)
WATCH_PIECE, _PIVOTS, _MORE_PIVOTS, _HISTORIES, _FRONTIERS, _SPEND = AGGREGATE_PIECES

#: The piece each measure's pivot is read in, by measure: one for each of :data:`PIVOT_MEASURES`.
_PIVOT_PIECES = {
    METRIC_COMPOSITE: WATCH_PIECE,
    METRIC_TRANSCRIPT: WATCH_PIECE,
    METRIC_OUTCOME: _PIVOTS,
    "goal_state": _PIVOTS,
    "cost_usd": _MORE_PIVOTS,
    "score": _MORE_PIVOTS,
}

#: The piece each measure's history is read in, by measure: one for each of :data:`MEASURES`.
_HISTORY_PIECES = {
    METRIC_COMPOSITE: _HISTORIES,
    METRIC_TRANSCRIPT: _HISTORIES,
    METRIC_OUTCOME: _HISTORIES,
    "cost_usd": _FRONTIERS,
    "total_ms": _FRONTIERS,
}


def _pieces_by_measure(pieces: dict[str, str], measures: tuple[str, ...], what: str) -> dict[str, str]:
    """``pieces``, checked to give each of ``measures`` exactly one piece of :data:`AGGREGATE_PIECES` and no other
    measure one: a measure added to ``measures`` and given no piece fails here by name, never read in no piece."""
    unmapped = [measure for measure in measures if measure not in pieces]
    assert not unmapped, f"{what} measures read in no piece of the aggregates family: {unmapped}; give each a piece"
    unread = sorted(set(pieces) - set(measures))
    assert not unread, f"{what} pieces for measures the family does not read: {unread}"
    strays = {measure: piece for measure, piece in pieces.items() if piece not in AGGREGATE_PIECES}
    assert not strays, f"{what} measures in a piece that is not one of AGGREGATE_PIECES: {strays}"
    return pieces


def _aggregate_reads(
    read: Campaign, steps: list[tuple[str, str]], *, lenses: bool
) -> list[tuple[str, Callable[[], str]]]:
    """Each read of the aggregates family, in its order, beside the piece (:data:`AGGREGATE_PIECES`) it is read in."""
    host, scope_id = read.host, read.scope_id
    reads: list[tuple[str, Callable[[], str]]] = []
    for measure, run_id in steps:

        def checked(measure: str = measure, run_id: str = run_id) -> str:
            watched = RegressionWatch(host=host, sink=_unused_sink, measures=(measure,))
            return _json([alert.model_dump(mode="json") for alert in watched.check(run_id, scope_id)])

        reads.append((WATCH_PIECE, checked))
    if not lenses:
        return reads
    pivot_pieces = _pieces_by_measure(_PIVOT_PIECES, PIVOT_MEASURES, "pivot")
    for measure in PIVOT_MEASURES:

        def pivoted(measure: str = measure) -> str:
            return scope_pivot(
                host, scope_id, row_factor="model", column_factor="test_case_id", metric=measure
            ).model_dump_json()

        reads.append((pivot_pieces[measure], pivoted))
    history_pieces = _pieces_by_measure(_HISTORY_PIECES, MEASURES, "history")
    for measure in MEASURES:

        def seriesed(measure: str = measure) -> str:
            return scope_history(host, scope_id, metric=measure).model_dump_json()

        reads.append((history_pieces[measure], seriesed))
    reads += [
        (_FRONTIERS, lambda: scope_frontier(host, scope_id).model_dump_json()),
        (_FRONTIERS, lambda: scope_frontier(host, scope_id, bar=0.5).model_dump_json()),
        (_SPEND, lambda: _json(program_budget(host.storage, scope_id, list_runs=_lister(host)))),
        (_SPEND, lambda: _json(orphaned_runs(host.storage, scope_id, list_runs=_lister(host)))),
        (
            _SPEND,
            lambda: _json(comparison_sets(host.storage, scope_id, list_runs=_lister(host), profile=host.profile)),
        ),
        (
            _SPEND,
            lambda: _json(
                comparison_sets(
                    host.storage, scope_id, list_runs=_lister(host), profile=host.profile, campaign_id=read.campaign_id
                )
            ),
        ),
    ]
    return reads


def read_aggregates(
    read: Campaign, steps: list[tuple[str, str]], *, lenses: bool = True, piece: str | None = None
) -> list[str]:
    """The aggregates family: the regression watch on ``steps``, then each lens over the campaign's scope (unless
    ``lenses`` is off); or only its reads in ``piece`` (:data:`AGGREGATE_PIECES`), in the family's order."""
    return [output() for at, output in _aggregate_reads(read, steps, lenses=lenses) if piece in (None, at)]


async def _unused_sink(alert: RegressionAlert) -> None:
    """The watch's sink: never called, since the watch is only asked to ``check``."""
    raise AssertionError(f"check delivers nothing, yet {alert} was delivered")


def read_planning(read: Campaign) -> list[str]:
    """The planning family: the block a launch estimate carries."""
    block = detectable_effects(
        read.host, read.scope_id, read.template_id, n_cases=read.n_cases, k_runs=read.k_runs, n_arms=read.n_arms
    )
    return [block.model_dump_json()]


def recorded(read: Campaign, family: Callable[..., list[str]], *args: Any) -> tuple[ResultAccess, list[str], list[str]]:
    """``family`` over ``read``: what it read of the results, its outputs recorded, and its outputs unrecorded."""
    plain = family(read, *args)
    with recording_results(), recording() as access:
        outputs = family(read, *args)
    return access, outputs, plain


#: Each family's reader, and the campaigns it is read over (the planning block over those the oracle plans for).
FAMILIES: dict[str, tuple[Callable[..., list[str]], tuple[str, ...]]] = {
    "bundle": (read_bundle, CAMPAIGNS),
    "aggregates": (read_aggregates, (*CAMPAIGNS, "regressed")),
    "planning": (read_planning, ("scaled", "toyhost", "courierhost", "enriched")),
}


def parts(family: str, name: str) -> tuple[str, ...]:
    """The parts ``family`` is read in over the campaign ``name``, one test each: a recorded read of a
    production-shaped campaign is minutes of work, and one test doing all of it holds a runner's memory that long.
    The bundle family reads in :data:`BUNDLE_PARTS` and the aggregates in :data:`AGGREGATE_PIECES` (over the regressed
    campaign its regression watch's piece alone, being read without its lenses); planning's part is ``""``, its whole
    read."""
    if family == "bundle":
        return BUNDLE_PARTS
    if family == "aggregates":
        return (WATCH_PIECE,) if name == "regressed" else AGGREGATE_PIECES
    return ("",)


#: Every ``(family, campaign, part)`` read.
READS = tuple(
    (family, name, part) for family, (_, names) in FAMILIES.items() for name in names for part in parts(family, name)
)


@dataclass(frozen=True)
class Measured:
    """One family read over one campaign: what it read, whether the recorder moved its output, how many regressed
    steps the regression watch was checked on, and the results its bundles list as trials (the bundle family only)."""

    access: ResultAccess
    moved: bool
    regressed_steps: int
    listed_trials: frozenset[str] | None


def listed_trials(outputs: list[str], n_aspects: int) -> frozenset[str]:
    """The ids of the results the bundle family's aspect bundles list as trials (the assembly's first ``n_aspects``
    outputs, each an aspect's JSON then its fingerprint)."""
    decoder = json.JSONDecoder()
    return frozenset(
        str(row["result_id"])
        for output in outputs[:n_aspects]
        for row in decoder.raw_decode(output)[0].get("trials", [])
    )


@functools.cache
def measured(family: str, name: str, part: str = "") -> Measured:
    """``family``'s ``part`` (:func:`parts`) read over the campaign ``name``, recorded, once per process."""
    reader, _ = FAMILIES[family]
    read = campaign(name)
    args: tuple[Any, ...] = ()
    steps: list[tuple[str, str]] = []
    family_reader = reader
    if family == "aggregates":
        # only the watch's piece reads the regressed steps, which take every measure's history to find
        steps = regressed_steps(read) if part == WATCH_PIECE else []
        args = (steps,)
        family_reader = functools.partial(reader, lenses=name != "regressed", piece=part)
    if family == "bundle":
        args = (part,)
    listed = None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(analysis_service, "utc_now_iso", lambda: REPORT_NOW)
        access, outputs, plain = recorded(read, family_reader, *args)
        if family == "bundle":
            # A page lists the trials of the bundle it assembles, which is the assembly's, read here unrecorded: its
            # outputs are each aspect's bundle, then the campaign's frame.
            assembled = plain if part == ASSEMBLY else read_bundle(read, ASSEMBLY)
            listed = listed_trials(assembled, len(assembled) - 1)
    return Measured(access, outputs != plain, len(steps), listed)


def prose_pins(sites: dict[str, frozenset[str]]) -> frozenset[str]:
    """Each pinned prose read as ``"<path> at <module function>"``."""
    return frozenset(f"{path} at {where}" for path, wheres in sites.items() for where in wheres)


def _where(site: str) -> str:
    """A call site as a prose pin names it: its module and function, without the line that moves with every edit."""
    location, function = site.split(" ", 1)
    return f"{location.rsplit(':', 1)[0]} {function}"


#: Every attribute path each family reads of a result, over every campaign it is read over (see the module
#: docstring for the path syntax). Sizes: bundle 205, aggregates 105, planning 134.
#:
#: Planning reads ``rubric_scores[].clears()`` and the names of the dimensions a judge could not tell on
#: (``judge_cannot_tell`` at ``kernel/scoring.py _capability_cannot_tell``, :data:`PROSE_SITES`) since the launch
#: estimate came to plan the trial pass rate: it ends each earlier trial as the bundle's census does
#: (``kernel.scoring.trial_verdict``), so a score under the bar fails it and a judge that could not tell loses it. Both
#: are carried by every reading on the planning read's path, which leaves out only the verbatim fields and the judge's
#: reasoning; ``test_rerun_size.py`` holds the estimate's pass rate to the bundle's trial rows on a run with such
#: trials. The names are read, not only whether there are any: a declared pass check is lost only where the judge
#: could not tell on that dimension.
#:
#: The measure walk reads each model type's declared fields, never the judge's prose
#: (``analysis/bundle/measures.py``), so no family reads ``judge_reasoning``, ``world_events`` or ``kind_payload``
#: through it, and planning reads no score's ``reasoning``.
#:
#: ``judge_rescores[].rejudged_at`` (judges D1): when a re-judge was made dates it as a look at the result's contrasts
#: (``aspect_looks``), which a count of re-judges alone cannot place after the first look. It reaches only the looks
#: count, outside every digest and fingerprint, so a re-judge's time moves no verdict, interval or figure. So do
#: ``claim_rescores[].rejudged_at`` and ``claim_regrades[].rejudged_at``: a re-judge of a result's claim criteria, or
#: their re-grade under a later definition, changes its claim readings, and the looks count reads every kind of
#: re-judge record through one owner (``rejudge_records``).
#:
#: Every record list a result carries is filled in the enriched campaign, so its items' fields are measured, with
#: three exceptions: ``judge_rescores[].usage[]``, ``claim_rescores[].usage[]`` and ``claim_regrades[].usage[]`` (no
#: family reads a re-judge's or a re-grade's own usage rows, so the reading leaves them out), ``judge_cut_short{}`` (carried whole by the reading; no campaign
#: carries a cut-short judge answer, so its items' fields are unmeasured; one item read is known by reading the code,
#: ``.sent_settings`` at ``analysis/bundle/cell_reads.py``), and ``claim_tallies{}`` with ``claim_failures{}`` (carried
#: whole; no campaign here is claim-graded, so each tally's counts are unmeasured; ``tests/test_claim_ranking.py``
#: reads a claim-graded campaign's).
PINNED: dict[str, frozenset[str]] = {
    "bundle": frozenset(
        {
            "account_refused",
            "async_deliveries",
            "async_deliveries[].acknowledged_turn",
            "async_deliveries[].cost_usd",
            "async_deliveries[].delivered_items",
            "async_deliveries[].delivered_turn",
            "async_deliveries[].elapsed_ms",
            "async_deliveries[].error",
            "async_deliveries[].input_tokens",
            "async_deliveries[].llm_calls",
            "async_deliveries[].model",
            "async_deliveries[].model_copy()",
            "async_deliveries[].output_tokens",
            "async_deliveries[].price_source",
            "async_deliveries[].reasoning_tokens",
            "async_deliveries[].requested_by",
            "async_deliveries[].served_model",
            "async_deliveries[].served_provider",
            "async_deliveries[].status",
            "async_deliveries[].substituted",
            "async_deliveries[].summary",
            "async_deliveries[].tool",
            "candidate_error",
            "candidate_code_raised",
            "candidate_instance_id",
            "candidate_kind",
            "cost_roles",
            "cost_usd",
            "covariates",
            "doc_type",
            "eval_run_id",
            "goal_state_outcomes",
            "goal_state_outcomes[].detail",
            "goal_state_outcomes[].expression",
            "goal_state_outcomes[].passed",
            "has_trace",
            "host_measures",
            "id",
            "identity_version",
            "infra_error",
            "judge_cannot_tell",
            "judge_cannot_tell_boundary",
            "judge_config_ids",
            "judge_cut_short",
            "claim_cut",
            "claim_failures",
            "claim_tallies",
            "unit_scores",
            "judge_error",
            "judge_model",
            "judge_repeats",
            "judge_repeats[].judge_config_ids",
            "judge_repeats[].sample",
            "judge_repeats[].scores",
            "judge_repeats[].scores[].cannot_tell",
            "judge_repeats[].scores[].dim",
            "judge_repeats[].scores[].first_judge_config_id",
            "judge_repeats[].scores[].first_judge_sent_settings",
            "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
            "judge_repeats[].scores[].first_judge_temperature",
            "judge_repeats[].scores[].first_score",
            "judge_repeats[].scores[].first_served_model",
            "judge_repeats[].scores[].repeat",
            "judge_repeats[].scores[].repeat.judge_sent_settings",
            "judge_repeats[].scores[].repeat.judge_sent_settings.model_dump()",
            "judge_repeats[].scores[].repeat.judge_sent_settings.==",
            "judge_repeats[].scores[].repeat.judge_temperature",
            "judge_repeats[].scores[].repeat.score",
            "judge_repeats[].scores[].repeat.served_model",
            "judge_repeats[].scores[].scale",
            "judge_rescores",
            "claim_rescores",
            "claim_rescores[].cost_usd",
            "claim_rescores[].rejudged_at",
            "claim_regrades",
            "claim_regrades[].cost_usd",
            "claim_regrades[].rejudged_at",
            "judge_rescores[].cost_usd",
            "judge_rescores[].rejudged_at",
            "judge_score()",
            "judge_scores()",
            "judge_seconds",
            "judge_seconds[].judge",
            "judge_seconds[].judge.model",
            "judge_seconds[].judge.temperature",
            "judge_seconds[].judge_config_ids",
            "judge_seconds[].pass_id",
            "judge_seconds[].scores",
            "judge_seconds[].scores[].dim",
            "judge_seconds[].scores[].first_judge_config_id",
            "judge_seconds[].scores[].first_judge_sent_settings",
            "judge_seconds[].scores[].first_judge_sent_settings.model_dump()",
            "judge_seconds[].scores[].first_judge_temperature",
            "judge_seconds[].scores[].first_score",
            "judge_seconds[].scores[].first_served_model",
            "judge_seconds[].scores[].scale",
            "judge_seconds[].scores[].second",
            "judge_seconds[].scores[].second.judge_sent_settings",
            "judge_seconds[].scores[].second.judge_sent_settings.model_dump()",
            "judge_seconds[].scores[].second.score",
            "judge_seconds[].scores[].second.served_model",
            "k_iteration",
            "latency",
            "latency.async_wait_ms",
            "latency.judge_ms",
            "latency.llm_ms",
            "latency.tool_ms",
            "latency.total_ms",
            "lease_epoch",
            "metered_calls",
            "metered_calls_refused",
            "model",
            "model_copy()",
            # The evidence digest (`analysis.bundle.evidence`): under the recorder a reading is the stored result,
            # which is digested as its dump cut to what a reading carries.
            "model_dump()",
            "model_unserved",
            "judging_set_aside",
            "outcome_score",
            "outcome_score.axis",
            "outcome_score.criterion_fingerprint",
            "outcome_score.dim",
            "outcome_score.judge_sent_settings",
            "outcome_score.judge_sent_settings.==",
            "outcome_score.judge_sent_settings.max_tokens",
            "outcome_score.judge_sent_settings.model_dump()",
            "outcome_score.judge_sent_settings.reasoning_effort",
            "outcome_score.judge_sent_settings.reasoning_max_tokens",
            "outcome_score.judge_sent_settings.strict_output",
            "outcome_score.judge_sent_settings.unsent_reasoning_max_tokens",
            "outcome_score.judge_temperature",
            "outcome_score.label_key",
            "outcome_score.output_fingerprint",
            "outcome_score.reasoning",
            "outcome_score.scale",
            "outcome_score.score",
            "outcome_score.served_model",
            "phase_timings",
            "precondition_outcomes",
            "precondition_outcomes[].detail",
            "precondition_outcomes[].expression",
            "precondition_outcomes[].presumes",
            "rubric_scores",
            "rubric_scores[].axis",
            "rubric_scores[].clears()",
            "rubric_scores[].criterion_fingerprint",
            "rubric_scores[].dim",
            "rubric_scores[].judge_sent_settings",
            "rubric_scores[].judge_sent_settings.==",
            "rubric_scores[].judge_sent_settings.model_dump()",
            "rubric_scores[].judge_sent_settings.strict_output",
            "rubric_scores[].judge_temperature",
            "rubric_scores[].label_key",
            "rubric_scores[].normalized",
            "rubric_scores[].output_fingerprint",
            "rubric_scores[].reasoning",
            "rubric_scores[].scale",
            "rubric_scores[].score",
            "rubric_scores[].served_model",
            "runner_error",
            "schema_minor",
            "schema_version",
            "scope_id",
            "scored_at",
            "stop_cause",
            "subject_id",
            "superseded_spend_usd",
            "termination",
            "test_case_id",
            "transcript_score",
            "transcript_score.axis",
            "transcript_score.criterion_fingerprint",
            "transcript_score.dim",
            "transcript_score.judge_sent_settings",
            "transcript_score.judge_sent_settings.==",
            "transcript_score.judge_sent_settings.model_dump()",
            "transcript_score.judge_sent_settings.strict_output",
            "transcript_score.judge_temperature",
            "transcript_score.label_key",
            "transcript_score.output_fingerprint",
            "transcript_score.reasoning",
            "transcript_score.scale",
            "transcript_score.score",
            "transcript_score.served_model",
            "turns_delivered",
            "usage",
            "usage[].actor_id",
            "usage[].answers_nothing",
            "usage[].call_count",
            "usage[].completion_tokens",
            "usage[].cost_usd",
            "usage[].model",
            "usage[].price_source",
            "usage[].prompt_tokens",
            "usage[].provider",
            "usage[].provider_unit",
            "usage[].provider_units",
            "usage[].purpose",
            "usage[].reasoning_tokens",
            "usage[].role",
            "usage[].sent_settings",
            "usage[].sent_settings[].==",
            "usage[].sent_settings[].model_dump()",
            "usage[].sent_settings[].reasoning_max_tokens",
            "usage[].sent_settings[].strict_output",
            "usage[].served_model",
            "usage[].served_provider",
            "usage[].unanswered_lost",
            "usage[].maybe_billed_sends",
            "usage[].unanswered_retried",
            "variant_key",
            "written_over",
        }
    ),
    "aggregates": frozenset(
        {
            "async_deliveries",
            "async_deliveries[].model_copy()",
            "async_deliveries[].substituted",
            "candidate_error",
            "candidate_code_raised",
            "candidate_kind",
            "cost_roles",
            "cost_usd",
            "covariates",
            "eval_run_id",
            "goal_state_outcomes",
            "goal_state_outcomes[].expression",
            "goal_state_outcomes[].passed",
            "host_measures",
            "id",
            "identity_version",
            "infra_error",
            "judge_cannot_tell",
            "judge_cannot_tell_boundary",
            "judge_config_ids",
            "judge_cut_short",
            "claim_cut",
            "claim_failures",
            "claim_tallies",
            "unit_scores",
            "judge_error",
            "judge_model",
            "judge_repeats",
            "judge_repeats[].judge_config_ids",
            "judge_repeats[].scores",
            "judge_repeats[].scores[].cannot_tell",
            "judge_repeats[].scores[].dim",
            "judge_repeats[].scores[].first_judge_config_id",
            "judge_repeats[].scores[].first_judge_sent_settings",
            "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
            "judge_repeats[].scores[].first_judge_temperature",
            "judge_repeats[].scores[].first_score",
            "judge_repeats[].scores[].first_served_model",
            "judge_repeats[].scores[].repeat",
            "judge_repeats[].scores[].repeat.judge_sent_settings",
            "judge_repeats[].scores[].repeat.judge_sent_settings.==",
            "judge_repeats[].scores[].repeat.judge_temperature",
            "judge_repeats[].scores[].repeat.score",
            "judge_repeats[].scores[].repeat.served_model",
            "judge_repeats[].scores[].scale",
            "judge_score()",
            "judge_scores()",
            "k_iteration",
            "latency",
            "latency.async_wait_ms",
            "latency.judge_ms",
            "latency.llm_ms",
            "latency.tool_ms",
            "latency.total_ms",
            "model",
            "model_copy()",
            "model_unserved",
            "judging_set_aside",
            "outcome_score",
            "outcome_score.criterion_fingerprint",
            "outcome_score.dim",
            "outcome_score.judge_sent_settings",
            "outcome_score.judge_sent_settings.model_dump()",
            "outcome_score.judge_temperature",
            "outcome_score.label_key",
            "outcome_score.output_fingerprint",
            "outcome_score.scale",
            "outcome_score.score",
            "outcome_score.served_model",
            "rubric_scores",
            "rubric_scores[].axis",
            "rubric_scores[].clears()",
            "rubric_scores[].criterion_fingerprint",
            "rubric_scores[].dim",
            "rubric_scores[].judge_sent_settings",
            "rubric_scores[].judge_sent_settings.model_dump()",
            "rubric_scores[].judge_temperature",
            "rubric_scores[].label_key",
            "rubric_scores[].normalized",
            "rubric_scores[].output_fingerprint",
            "rubric_scores[].scale",
            "rubric_scores[].score",
            "rubric_scores[].served_model",
            "scope_id",
            "scored_at",
            "subject_id",
            "termination",
            "test_case_id",
            "transcript_score",
            "transcript_score.criterion_fingerprint",
            "transcript_score.dim",
            "transcript_score.judge_sent_settings",
            "transcript_score.judge_sent_settings.model_dump()",
            "transcript_score.judge_temperature",
            "transcript_score.label_key",
            "transcript_score.output_fingerprint",
            "transcript_score.scale",
            "transcript_score.score",
            "transcript_score.served_model",
            "turns_delivered",
            "usage",
            "usage[].answers_nothing",
            "usage[].cost_usd",
            "usage[].role",
            "usage[].sent_settings",
            "usage[].sent_settings[].model_dump()",
            "usage[].served_model",
            "variant_key",
        }
    ),
    "planning": frozenset(
        {
            "async_deliveries",
            "async_deliveries[].acknowledged_turn",
            "async_deliveries[].cost_usd",
            "async_deliveries[].delivered_items",
            "async_deliveries[].delivered_turn",
            "async_deliveries[].elapsed_ms",
            "async_deliveries[].error",
            "async_deliveries[].input_tokens",
            "async_deliveries[].llm_calls",
            "async_deliveries[].model",
            "async_deliveries[].model_copy()",
            "async_deliveries[].output_tokens",
            "async_deliveries[].price_source",
            "async_deliveries[].reasoning_tokens",
            "async_deliveries[].requested_by",
            "async_deliveries[].served_model",
            "async_deliveries[].served_provider",
            "async_deliveries[].status",
            "async_deliveries[].substituted",
            "async_deliveries[].summary",
            "async_deliveries[].tool",
            "candidate_error",
            "candidate_code_raised",
            "candidate_instance_id",
            "candidate_kind",
            "cost_roles",
            "cost_usd",
            "covariates",
            "doc_type",
            "eval_run_id",
            "goal_state_outcomes",
            "goal_state_outcomes[].detail",
            "goal_state_outcomes[].expression",
            "goal_state_outcomes[].passed",
            "host_measures",
            "id",
            "identity_version",
            "infra_error",
            "judge_cannot_tell",
            "judge_cannot_tell_boundary",
            "judge_config_ids",
            "judge_cut_short",
            "claim_cut",
            "claim_failures",
            "claim_tallies",
            "unit_scores",
            "judge_error",
            "judge_model",
            "k_iteration",
            "latency",
            "latency.async_wait_ms",
            "latency.judge_ms",
            "latency.llm_ms",
            "latency.tool_ms",
            "latency.total_ms",
            "lease_epoch",
            "metered_calls",
            "metered_calls_refused",
            "model",
            "model_copy()",
            "model_unserved",
            "judging_set_aside",
            "outcome_score",
            "outcome_score.axis",
            "outcome_score.criterion_fingerprint",
            "outcome_score.dim",
            "outcome_score.judge_sent_settings",
            "outcome_score.judge_sent_settings.model_dump()",
            "outcome_score.judge_temperature",
            "outcome_score.output_fingerprint",
            "outcome_score.scale",
            "outcome_score.score",
            "outcome_score.served_model",
            "phase_timings",
            "precondition_outcomes",
            "precondition_outcomes[].detail",
            "precondition_outcomes[].expression",
            "precondition_outcomes[].presumes",
            "rubric_scores",
            "rubric_scores[].axis",
            "rubric_scores[].clears()",
            "rubric_scores[].criterion_fingerprint",
            "rubric_scores[].dim",
            "rubric_scores[].judge_sent_settings",
            "rubric_scores[].judge_sent_settings.model_dump()",
            "rubric_scores[].judge_temperature",
            "rubric_scores[].normalized",
            "rubric_scores[].output_fingerprint",
            "rubric_scores[].scale",
            "rubric_scores[].score",
            "rubric_scores[].served_model",
            "runner_error",
            "schema_minor",
            "schema_version",
            "scope_id",
            "scored_at",
            "stop_cause",
            "subject_id",
            "superseded_spend_usd",
            "termination",
            "test_case_id",
            "transcript_score",
            "transcript_score.axis",
            "transcript_score.criterion_fingerprint",
            "transcript_score.dim",
            "transcript_score.judge_sent_settings",
            "transcript_score.judge_sent_settings.model_dump()",
            "transcript_score.judge_temperature",
            "transcript_score.output_fingerprint",
            "transcript_score.scale",
            "transcript_score.score",
            "transcript_score.served_model",
            "turns_delivered",
            "usage",
            "usage[].actor_id",
            "usage[].answers_nothing",
            "usage[].call_count",
            "usage[].completion_tokens",
            "usage[].cost_usd",
            "usage[].model",
            "usage[].price_source",
            "usage[].prompt_tokens",
            "usage[].provider",
            "usage[].provider_unit",
            "usage[].provider_units",
            "usage[].purpose",
            "usage[].reasoning_tokens",
            "usage[].role",
            "usage[].sent_settings",
            "usage[].sent_settings[].model_dump()",
            "usage[].served_model",
            "usage[].served_provider",
            "usage[].unanswered_lost",
            "usage[].maybe_billed_sends",
            "usage[].unanswered_retried",
            "variant_key",
            "written_over",
        }
    ),
}

#: What each campaign leaves unread of its family's pinned set: a campaign whose results carry no latency, no
#: judge, no record list or no host measure reads none of those attributes; a campaign missing here reads them
#: all.
UNREAD: dict[str, dict[str, frozenset[str]]] = {
    "bundle": {
        "scaled": frozenset(
            {
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].sample",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "claim_rescores[].cost_usd",
                "claim_rescores[].rejudged_at",
                "claim_regrades[].cost_usd",
                "claim_regrades[].rejudged_at",
                "judge_rescores[].cost_usd",
                "judge_rescores[].rejudged_at",
                "judge_seconds[].judge",
                "judge_seconds[].judge.model",
                "judge_seconds[].judge.temperature",
                "judge_seconds[].judge_config_ids",
                "judge_seconds[].pass_id",
                "judge_seconds[].scores",
                "judge_seconds[].scores[].dim",
                "judge_seconds[].scores[].first_judge_config_id",
                "judge_seconds[].scores[].first_judge_sent_settings",
                "judge_seconds[].scores[].first_judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].first_judge_temperature",
                "judge_seconds[].scores[].first_score",
                "judge_seconds[].scores[].first_served_model",
                "judge_seconds[].scores[].scale",
                "judge_seconds[].scores[].second",
                "judge_seconds[].scores[].second.judge_sent_settings",
                "judge_seconds[].scores[].second.judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].second.score",
                "judge_seconds[].scores[].second.served_model",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "usage[].sent_settings",
                "usage[].sent_settings[].==",
                "usage[].sent_settings[].model_dump()",
                "usage[].sent_settings[].reasoning_max_tokens",
                "usage[].sent_settings[].strict_output",
            }
        ),
        "scaled_two_aspects": frozenset(
            {
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].sample",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "claim_rescores[].cost_usd",
                "claim_rescores[].rejudged_at",
                "claim_regrades[].cost_usd",
                "claim_regrades[].rejudged_at",
                "judge_rescores[].cost_usd",
                "judge_rescores[].rejudged_at",
                "judge_seconds[].judge",
                "judge_seconds[].judge.model",
                "judge_seconds[].judge.temperature",
                "judge_seconds[].judge_config_ids",
                "judge_seconds[].pass_id",
                "judge_seconds[].scores",
                "judge_seconds[].scores[].dim",
                "judge_seconds[].scores[].first_judge_config_id",
                "judge_seconds[].scores[].first_judge_sent_settings",
                "judge_seconds[].scores[].first_judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].first_judge_temperature",
                "judge_seconds[].scores[].first_score",
                "judge_seconds[].scores[].first_served_model",
                "judge_seconds[].scores[].scale",
                "judge_seconds[].scores[].second",
                "judge_seconds[].scores[].second.judge_sent_settings",
                "judge_seconds[].scores[].second.judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].second.score",
                "judge_seconds[].scores[].second.served_model",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "usage[].sent_settings",
                "usage[].sent_settings[].==",
                "usage[].sent_settings[].model_dump()",
                "usage[].sent_settings[].reasoning_max_tokens",
                "usage[].sent_settings[].strict_output",
            }
        ),
        "toyhost": frozenset(
            {
                "candidate_code_raised",
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "judge_cut_short",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].sample",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "claim_rescores[].cost_usd",
                "claim_rescores[].rejudged_at",
                "claim_regrades[].cost_usd",
                "claim_regrades[].rejudged_at",
                "judge_rescores[].cost_usd",
                "judge_rescores[].rejudged_at",
                "judge_seconds[].judge",
                "judge_seconds[].judge.model",
                "judge_seconds[].judge.temperature",
                "judge_seconds[].judge_config_ids",
                "judge_seconds[].pass_id",
                "judge_seconds[].scores",
                "judge_seconds[].scores[].dim",
                "judge_seconds[].scores[].first_judge_config_id",
                "judge_seconds[].scores[].first_judge_sent_settings",
                "judge_seconds[].scores[].first_judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].first_judge_temperature",
                "judge_seconds[].scores[].first_score",
                "judge_seconds[].scores[].first_served_model",
                "judge_seconds[].scores[].scale",
                "judge_seconds[].scores[].second",
                "judge_seconds[].scores[].second.judge_sent_settings",
                "judge_seconds[].scores[].second.judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].second.score",
                "judge_seconds[].scores[].second.served_model",
                "model_copy()",
                "judging_set_aside",
                "outcome_score.axis",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.==",
                "outcome_score.judge_sent_settings.max_tokens",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_sent_settings.reasoning_effort",
                "outcome_score.judge_sent_settings.reasoning_max_tokens",
                "outcome_score.judge_sent_settings.strict_output",
                "outcome_score.judge_sent_settings.unsent_reasoning_max_tokens",
                "outcome_score.judge_temperature",
                "outcome_score.label_key",
                "outcome_score.output_fingerprint",
                "outcome_score.reasoning",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "rubric_scores[].judge_sent_settings.==",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "rubric_scores[].judge_sent_settings.strict_output",
                "transcript_score.axis",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.==",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_sent_settings.strict_output",
                "transcript_score.judge_temperature",
                "transcript_score.label_key",
                "transcript_score.output_fingerprint",
                "transcript_score.reasoning",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "usage[].sent_settings",
                "usage[].sent_settings[].==",
                "usage[].sent_settings[].model_dump()",
                "usage[].sent_settings[].reasoning_max_tokens",
                "usage[].sent_settings[].strict_output",
            }
        ),
        "courierhost": frozenset(
            {
                "candidate_code_raised",
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "goal_state_outcomes[].detail",
                "goal_state_outcomes[].expression",
                "goal_state_outcomes[].passed",
                "judge_cut_short",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].sample",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "claim_rescores[].cost_usd",
                "claim_rescores[].rejudged_at",
                "claim_regrades[].cost_usd",
                "claim_regrades[].rejudged_at",
                "judge_rescores[].cost_usd",
                "judge_rescores[].rejudged_at",
                "judge_score()",
                "judge_scores()",
                "judge_seconds[].judge",
                "judge_seconds[].judge.model",
                "judge_seconds[].judge.temperature",
                "judge_seconds[].judge_config_ids",
                "judge_seconds[].pass_id",
                "judge_seconds[].scores",
                "judge_seconds[].scores[].dim",
                "judge_seconds[].scores[].first_judge_config_id",
                "judge_seconds[].scores[].first_judge_sent_settings",
                "judge_seconds[].scores[].first_judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].first_judge_temperature",
                "judge_seconds[].scores[].first_score",
                "judge_seconds[].scores[].first_served_model",
                "judge_seconds[].scores[].scale",
                "judge_seconds[].scores[].second",
                "judge_seconds[].scores[].second.judge_sent_settings",
                "judge_seconds[].scores[].second.judge_sent_settings.model_dump()",
                "judge_seconds[].scores[].second.score",
                "judge_seconds[].scores[].second.served_model",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "judging_set_aside",
                "outcome_score.axis",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.==",
                "outcome_score.judge_sent_settings.max_tokens",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_sent_settings.reasoning_effort",
                "outcome_score.judge_sent_settings.reasoning_max_tokens",
                "outcome_score.judge_sent_settings.strict_output",
                "outcome_score.judge_sent_settings.unsent_reasoning_max_tokens",
                "outcome_score.judge_temperature",
                "outcome_score.label_key",
                "outcome_score.output_fingerprint",
                "outcome_score.reasoning",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "rubric_scores[].axis",
                "rubric_scores[].clears()",
                "rubric_scores[].criterion_fingerprint",
                "rubric_scores[].dim",
                "rubric_scores[].judge_sent_settings",
                "rubric_scores[].judge_sent_settings.==",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "rubric_scores[].judge_sent_settings.strict_output",
                "rubric_scores[].judge_temperature",
                "rubric_scores[].label_key",
                "rubric_scores[].normalized",
                "rubric_scores[].output_fingerprint",
                "rubric_scores[].reasoning",
                "rubric_scores[].scale",
                "rubric_scores[].score",
                "rubric_scores[].served_model",
                "transcript_score.axis",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.==",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_sent_settings.strict_output",
                "transcript_score.judge_temperature",
                "transcript_score.label_key",
                "transcript_score.output_fingerprint",
                "transcript_score.reasoning",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "usage[].sent_settings",
                "usage[].sent_settings[].==",
                "usage[].sent_settings[].model_dump()",
                "usage[].sent_settings[].reasoning_max_tokens",
                "usage[].sent_settings[].strict_output",
            }
        ),
        "enriched": frozenset(
            {
                "outcome_score.judge_sent_settings.max_tokens",
                "outcome_score.judge_sent_settings.reasoning_effort",
                "outcome_score.judge_sent_settings.unsent_reasoning_max_tokens",
            }
        ),
    },
    "aggregates": {
        "scaled": frozenset(
            {
                "async_deliveries[].model_copy()",
                "async_deliveries[].substituted",
                "judge_model",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "usage[].answers_nothing",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "scaled_two_aspects": frozenset(
            {
                "async_deliveries[].model_copy()",
                "async_deliveries[].substituted",
                "judge_model",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "usage[].answers_nothing",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "toyhost": frozenset(
            {
                "candidate_code_raised",
                "async_deliveries[].model_copy()",
                "async_deliveries[].substituted",
                "judge_cut_short",
                "judge_model",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "model_copy()",
                "model_unserved",
                "judging_set_aside",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_temperature",
                "outcome_score.label_key",
                "outcome_score.output_fingerprint",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "termination",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_temperature",
                "transcript_score.label_key",
                "transcript_score.output_fingerprint",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "turns_delivered",
                "usage[].answers_nothing",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "courierhost": frozenset(
            {
                "candidate_code_raised",
                "async_deliveries[].model_copy()",
                "async_deliveries[].substituted",
                "goal_state_outcomes[].expression",
                "goal_state_outcomes[].passed",
                "judge_cut_short",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "judge_score()",
                "judge_scores()",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "model_unserved",
                "judging_set_aside",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_temperature",
                "outcome_score.label_key",
                "outcome_score.output_fingerprint",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "rubric_scores[].axis",
                "rubric_scores[].clears()",
                "rubric_scores[].criterion_fingerprint",
                "rubric_scores[].dim",
                "rubric_scores[].judge_sent_settings",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "rubric_scores[].judge_temperature",
                "rubric_scores[].label_key",
                "rubric_scores[].normalized",
                "rubric_scores[].output_fingerprint",
                "rubric_scores[].scale",
                "rubric_scores[].score",
                "rubric_scores[].served_model",
                "termination",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_temperature",
                "transcript_score.label_key",
                "transcript_score.output_fingerprint",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "turns_delivered",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "enriched": frozenset(
            {
                "judge_model",
                "usage[].answers_nothing",
                "usage[].cost_usd",
            }
        ),
        # The regression watch reads host_measures (#1187), each claim tally's cut (#1439), and the claim criteria each
        # result lost, whose definitions pool apart (owner, 2026-12-11): a history step between runs read under
        # different definitions, or none recorded where a result holds a host measure or a claim tally, is a boundary
        # with no verdict across it.
        "regressed": frozenset(
            {
                "unit_scores",
                "async_deliveries",
                "async_deliveries[].model_copy()",
                "async_deliveries[].substituted",
                "candidate_kind",
                "cost_roles",
                "cost_usd",
                "goal_state_outcomes",
                "goal_state_outcomes[].expression",
                "goal_state_outcomes[].passed",
                "judge_cut_short",
                "judge_model",
                "judge_repeats[].judge_config_ids",
                "judge_repeats[].scores",
                "judge_repeats[].scores[].cannot_tell",
                "judge_repeats[].scores[].dim",
                "judge_repeats[].scores[].first_judge_config_id",
                "judge_repeats[].scores[].first_judge_sent_settings",
                "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
                "judge_repeats[].scores[].first_judge_temperature",
                "judge_repeats[].scores[].first_score",
                "judge_repeats[].scores[].first_served_model",
                "judge_repeats[].scores[].repeat",
                "judge_repeats[].scores[].repeat.judge_sent_settings",
                "judge_repeats[].scores[].repeat.judge_sent_settings.==",
                "judge_repeats[].scores[].repeat.judge_temperature",
                "judge_repeats[].scores[].repeat.score",
                "judge_repeats[].scores[].repeat.served_model",
                "judge_repeats[].scores[].scale",
                "k_iteration",
                "latency",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "model_unserved",
                "rubric_scores[].clears()",
                "scope_id",
                "scored_at",
                "termination",
                "turns_delivered",
                "usage[].answers_nothing",
                "usage[].cost_usd",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
    },
    "planning": {
        "scaled": frozenset(
            {
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "usage[].answers_nothing",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "toyhost": frozenset(
            {
                "async_deliveries",
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "candidate_code_raised",
                "candidate_error",
                "candidate_instance_id",
                "candidate_kind",
                "claim_cut",
                "claim_failures",
                "claim_tallies",
                "cost_roles",
                "cost_usd",
                "covariates",
                "doc_type",
                "eval_run_id",
                "goal_state_outcomes",
                "goal_state_outcomes[].detail",
                "goal_state_outcomes[].expression",
                "goal_state_outcomes[].passed",
                "host_measures",
                "id",
                "identity_version",
                "infra_error",
                "judge_cannot_tell",
                "judge_cannot_tell_boundary",
                "judge_config_ids",
                "judge_cut_short",
                "judge_error",
                "judge_model",
                "judging_set_aside",
                "k_iteration",
                "latency",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "lease_epoch",
                "metered_calls",
                "metered_calls_refused",
                "model",
                "model_copy()",
                "model_unserved",
                "outcome_score",
                "outcome_score.axis",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_temperature",
                "outcome_score.output_fingerprint",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "phase_timings",
                "precondition_outcomes",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "rubric_scores",
                "rubric_scores[].axis",
                "rubric_scores[].clears()",
                "rubric_scores[].criterion_fingerprint",
                "rubric_scores[].dim",
                "rubric_scores[].judge_sent_settings",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "rubric_scores[].judge_temperature",
                "rubric_scores[].normalized",
                "rubric_scores[].output_fingerprint",
                "rubric_scores[].scale",
                "rubric_scores[].score",
                "rubric_scores[].served_model",
                "runner_error",
                "schema_minor",
                "schema_version",
                "scope_id",
                "scored_at",
                "stop_cause",
                "subject_id",
                "superseded_spend_usd",
                "termination",
                "test_case_id",
                "transcript_score",
                "transcript_score.axis",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_temperature",
                "transcript_score.output_fingerprint",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "turns_delivered",
                "unit_scores",
                "usage",
                "usage[].actor_id",
                "usage[].answers_nothing",
                "usage[].call_count",
                "usage[].completion_tokens",
                "usage[].cost_usd",
                "usage[].maybe_billed_sends",
                "usage[].model",
                "usage[].price_source",
                "usage[].prompt_tokens",
                "usage[].provider",
                "usage[].provider_unit",
                "usage[].provider_units",
                "usage[].purpose",
                "usage[].reasoning_tokens",
                "usage[].role",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
                "usage[].served_model",
                "usage[].served_provider",
                "usage[].unanswered_lost",
                "usage[].unanswered_retried",
                "variant_key",
                "written_over",
            }
        ),
        "courierhost": frozenset(
            {
                "candidate_code_raised",
                "async_deliveries[].acknowledged_turn",
                "async_deliveries[].cost_usd",
                "async_deliveries[].delivered_items",
                "async_deliveries[].delivered_turn",
                "async_deliveries[].elapsed_ms",
                "async_deliveries[].error",
                "async_deliveries[].input_tokens",
                "async_deliveries[].llm_calls",
                "async_deliveries[].model",
                "async_deliveries[].model_copy()",
                "async_deliveries[].output_tokens",
                "async_deliveries[].price_source",
                "async_deliveries[].reasoning_tokens",
                "async_deliveries[].requested_by",
                "async_deliveries[].served_model",
                "async_deliveries[].served_provider",
                "async_deliveries[].status",
                "async_deliveries[].substituted",
                "async_deliveries[].summary",
                "async_deliveries[].tool",
                "goal_state_outcomes[].detail",
                "goal_state_outcomes[].expression",
                "goal_state_outcomes[].passed",
                "judge_cut_short",
                "latency.async_wait_ms",
                "latency.judge_ms",
                "latency.llm_ms",
                "latency.tool_ms",
                "latency.total_ms",
                "model_copy()",
                "model_unserved",
                "judging_set_aside",
                "outcome_score.axis",
                "outcome_score.criterion_fingerprint",
                "outcome_score.dim",
                "outcome_score.judge_sent_settings",
                "outcome_score.judge_sent_settings.model_dump()",
                "outcome_score.judge_temperature",
                "outcome_score.output_fingerprint",
                "outcome_score.scale",
                "outcome_score.score",
                "outcome_score.served_model",
                "precondition_outcomes[].detail",
                "precondition_outcomes[].expression",
                "precondition_outcomes[].presumes",
                "rubric_scores[].axis",
                "rubric_scores[].clears()",
                "rubric_scores[].criterion_fingerprint",
                "rubric_scores[].dim",
                "rubric_scores[].judge_sent_settings",
                "rubric_scores[].judge_sent_settings.model_dump()",
                "rubric_scores[].judge_temperature",
                "rubric_scores[].normalized",
                "rubric_scores[].output_fingerprint",
                "rubric_scores[].scale",
                "rubric_scores[].score",
                "rubric_scores[].served_model",
                "transcript_score.axis",
                "transcript_score.criterion_fingerprint",
                "transcript_score.dim",
                "transcript_score.judge_sent_settings",
                "transcript_score.judge_sent_settings.model_dump()",
                "transcript_score.judge_temperature",
                "transcript_score.output_fingerprint",
                "transcript_score.scale",
                "transcript_score.score",
                "transcript_score.served_model",
                "usage[].sent_settings",
                "usage[].sent_settings[].model_dump()",
            }
        ),
        "enriched": frozenset({"usage[].answers_nothing"}),
    },
}

#: Where each family reads judge prose: each prose path (a text read, or ``bool(...)`` for a truth test) and the
#: ``module function`` sites that read it, over every campaign.
PROSE_SITES: dict[str, dict[str, frozenset[str]]] = {
    "bundle": {
        "judge_cannot_tell": frozenset(
            {
                "analysis/bundle/trials.py _row",
                "analysis/reporting.py project_score_records",
                "kernel/result_condition.py judged_on_every_dim",
                "kernel/scoring.py _capability_cannot_tell",
                "kernel/scoring.py unread_readings",
            }
        ),
        "judge_repeats[].scores[].cannot_tell": frozenset(
            {
                "analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "outcome_score.reasoning": frozenset(
            {
                "analysis/bundle/trials.py _row",
            }
        ),
        "rubric_scores[].reasoning": frozenset(
            {
                "analysis/bundle/trials.py _row",
            }
        ),
        "transcript_score.reasoning": frozenset(
            {
                "analysis/bundle/trials.py _row",
            }
        ),
    },
    "aggregates": {
        "judge_cannot_tell": frozenset(
            {
                "analysis/reporting.py project_score_records",
                "kernel/result_condition.py judged_on_every_dim",
                "kernel/scoring.py _capability_cannot_tell",
            }
        ),
        "judge_repeats[].scores[].cannot_tell": frozenset(
            {
                "analysis/agreement.py self_agreement_of_repeats",
            }
        ),
    },
    "planning": {
        "judge_cannot_tell": frozenset(
            {
                "analysis/reporting.py project_score_records",
                "kernel/result_condition.py judged_on_every_dim",
                "kernel/scoring.py _capability_cannot_tell",
            }
        ),
    },
}

#: What each campaign leaves unread of its family's prose pins (:func:`prose_pins`), as :data:`UNREAD` does.
PROSE_UNREAD: dict[str, dict[str, frozenset[str]]] = {
    "bundle": {
        "scaled": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "scaled_two_aspects": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "toyhost": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
                "outcome_score.reasoning at analysis/bundle/trials.py _row",
                "transcript_score.reasoning at analysis/bundle/trials.py _row",
            }
        ),
        "enriched": frozenset({"judge_cannot_tell at kernel/scoring.py _capability_cannot_tell"}),
        "courierhost": frozenset(
            {
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
                "outcome_score.reasoning at analysis/bundle/trials.py _row",
                "rubric_scores[].reasoning at analysis/bundle/trials.py _row",
                "transcript_score.reasoning at analysis/bundle/trials.py _row",
            }
        ),
    },
    "aggregates": {
        "scaled": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "scaled_two_aspects": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "toyhost": frozenset(
            {
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "enriched": frozenset({"judge_cannot_tell at kernel/scoring.py _capability_cannot_tell"}),
        "courierhost": frozenset(
            {
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
        "regressed": frozenset(
            {
                "judge_cannot_tell at analysis/reporting.py project_score_records",
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
                "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
            }
        ),
    },
    "planning": {
        "enriched": frozenset({"judge_cannot_tell at kernel/scoring.py _capability_cannot_tell"}),
        "scaled": frozenset({"judge_cannot_tell at kernel/scoring.py _capability_cannot_tell"}),
        "toyhost": frozenset(
            {
                "judge_cannot_tell at analysis/reporting.py project_score_records",
                "judge_cannot_tell at kernel/result_condition.py judged_on_every_dim",
                "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
            }
        ),
    },
}


#: The family's pinned paths that every aggregates piece but the frontiers' leaves unread: the judge's repeats, latency
#: and the other fields only the piece holding the frontiers and the spend and latency histories reads.
_LEFT_BUT_BY_FRONTIERS = frozenset(
    {
        "async_deliveries[].model_copy()",
        "candidate_kind",
        "judge_model",
        "judge_repeats[].judge_config_ids",
        "judge_repeats[].scores",
        "judge_repeats[].scores[].cannot_tell",
        "judge_repeats[].scores[].dim",
        "judge_repeats[].scores[].first_judge_config_id",
        "judge_repeats[].scores[].first_judge_sent_settings",
        "judge_repeats[].scores[].first_judge_sent_settings.model_dump()",
        "judge_repeats[].scores[].first_judge_temperature",
        "judge_repeats[].scores[].first_score",
        "judge_repeats[].scores[].first_served_model",
        "judge_repeats[].scores[].repeat",
        "judge_repeats[].scores[].repeat.judge_sent_settings",
        "judge_repeats[].scores[].repeat.judge_sent_settings.==",
        "judge_repeats[].scores[].repeat.judge_temperature",
        "judge_repeats[].scores[].repeat.score",
        "judge_repeats[].scores[].repeat.served_model",
        "judge_repeats[].scores[].scale",
        "latency",
        "latency.async_wait_ms",
        "latency.judge_ms",
        "latency.llm_ms",
        "latency.tool_ms",
        "latency.total_ms",
        "model_copy()",
        "rubric_scores[].clears()",
        "termination",
        "turns_delivered",
    }
)

#: The paths of the family's pinned set that a pivot piece leaves unread besides: neither pivot piece reads them.
_PIVOTS_LEAVE = _LEFT_BUT_BY_FRONTIERS | frozenset(
    {
        "judge_repeats",
        "judge_score()",
        "judge_scores()",
        "outcome_score.criterion_fingerprint",
        "outcome_score.label_key",
        "outcome_score.output_fingerprint",
        "outcome_score.scale",
        "rubric_scores[].criterion_fingerprint",
        "rubric_scores[].label_key",
        "rubric_scores[].output_fingerprint",
        "scored_at",
        "transcript_score.criterion_fingerprint",
        "transcript_score.label_key",
        "transcript_score.output_fingerprint",
        "transcript_score.scale",
    }
)

#: Each aggregates piece's pin, as what it leaves of the family's (:data:`PINNED`): a piece reads exactly the
#: family's set less these, over its campaigns together. A path the family gains is named here for each piece that
#: does not read it, and :func:`test_the_aggregates_pieces_add_up_to_the_family_s_pin` holds the pieces to the family.
PIECE_LEAVES: dict[str, frozenset[str]] = {
    WATCH_PIECE: _LEFT_BUT_BY_FRONTIERS
    | frozenset(
        {
            "scored_at",
        }
    ),
    _PIVOTS: _PIVOTS_LEAVE,
    _MORE_PIVOTS: _PIVOTS_LEAVE,
    _HISTORIES: _LEFT_BUT_BY_FRONTIERS
    | frozenset(
        {
            "async_deliveries",
            "async_deliveries[].substituted",
            "cost_roles",
            "cost_usd",
            "goal_state_outcomes",
            "goal_state_outcomes[].expression",
            "goal_state_outcomes[].passed",
            "judge_config_ids",
            "judge_cut_short",
            "judge_repeats",
            "judge_score()",
            "judge_scores()",
            "k_iteration",
            "model_unserved",
            "outcome_score.criterion_fingerprint",
            "outcome_score.judge_sent_settings",
            "outcome_score.judge_sent_settings.model_dump()",
            "outcome_score.judge_temperature",
            "outcome_score.label_key",
            "outcome_score.output_fingerprint",
            "outcome_score.scale",
            "outcome_score.served_model",
            "rubric_scores[].criterion_fingerprint",
            "rubric_scores[].judge_sent_settings",
            "rubric_scores[].judge_sent_settings.model_dump()",
            "rubric_scores[].judge_temperature",
            "rubric_scores[].label_key",
            "rubric_scores[].output_fingerprint",
            "rubric_scores[].served_model",
            "scope_id",
            "scored_at",
            "transcript_score.criterion_fingerprint",
            "transcript_score.judge_sent_settings",
            "transcript_score.judge_sent_settings.model_dump()",
            "transcript_score.judge_temperature",
            "transcript_score.label_key",
            "transcript_score.output_fingerprint",
            "transcript_score.scale",
            "transcript_score.served_model",
            "unit_scores",
            "usage[].sent_settings",
            "usage[].sent_settings[].model_dump()",
        }
    ),
    _FRONTIERS: frozenset(
        {
            "k_iteration",
            "outcome_score.score",
            "scope_id",
            "scored_at",
            "transcript_score.score",
        }
    ),
    _SPEND: _LEFT_BUT_BY_FRONTIERS
    | frozenset(
        {
            "async_deliveries",
            "async_deliveries[].substituted",
            "candidate_code_raised",
            "candidate_error",
            "cost_roles",
            "cost_usd",
            "covariates",
            "goal_state_outcomes",
            "goal_state_outcomes[].expression",
            "goal_state_outcomes[].passed",
            "identity_version",
            "infra_error",
            "judge_cannot_tell",
            "judge_cannot_tell_boundary",
            "judge_cut_short",
            "judge_error",
            "judge_repeats",
            "judge_score()",
            "judge_scores()",
            "judging_set_aside",
            "k_iteration",
            "model_unserved",
            "outcome_score.criterion_fingerprint",
            "outcome_score.dim",
            "outcome_score.label_key",
            "outcome_score.output_fingerprint",
            "outcome_score.scale",
            "outcome_score.score",
            "rubric_scores[].axis",
            "rubric_scores[].criterion_fingerprint",
            "rubric_scores[].dim",
            "rubric_scores[].label_key",
            "rubric_scores[].normalized",
            "rubric_scores[].output_fingerprint",
            "rubric_scores[].scale",
            "rubric_scores[].score",
            "scope_id",
            "subject_id",
            "test_case_id",
            "transcript_score.criterion_fingerprint",
            "transcript_score.dim",
            "transcript_score.label_key",
            "transcript_score.output_fingerprint",
            "transcript_score.scale",
            "transcript_score.score",
            "unit_scores",
            "variant_key",
        }
    ),
}

#: What only the regression watch reads of its piece, so a campaign with no regressed step leaves unread there.
_ONLY_THE_WATCH_READS = frozenset(
    {
        "judge_repeats",
        "judge_score()",
        "judge_scores()",
        "outcome_score.criterion_fingerprint",
        "outcome_score.label_key",
        "outcome_score.output_fingerprint",
        "outcome_score.scale",
        "rubric_scores[].criterion_fingerprint",
        "rubric_scores[].label_key",
        "rubric_scores[].output_fingerprint",
        "transcript_score.criterion_fingerprint",
        "transcript_score.label_key",
        "transcript_score.output_fingerprint",
        "transcript_score.scale",
    }
)

#: The judge prose each aggregates piece reads, as its pins of the family's (:data:`PROSE_SITES`).
_JUDGED = "judge_cannot_tell at kernel/result_condition.py judged_on_every_dim"
_SCORED = "judge_cannot_tell at analysis/reporting.py project_score_records"
PIECE_PROSE: dict[str, frozenset[str]] = {
    WATCH_PIECE: frozenset({_JUDGED, _SCORED}),
    _PIVOTS: frozenset({_JUDGED, _SCORED}),
    _MORE_PIVOTS: frozenset({_JUDGED, _SCORED}),
    _HISTORIES: frozenset({_JUDGED}),
    _FRONTIERS: frozenset(
        {
            _JUDGED,
            "judge_cannot_tell at kernel/scoring.py _capability_cannot_tell",
            "judge_repeats[].scores[].cannot_tell at analysis/agreement.py self_agreement_of_repeats",
        }
    ),
    _SPEND: frozenset(),
}


def piece_unread(name: str, piece: str) -> frozenset[str]:
    """What the campaign ``name`` leaves unread of an aggregates ``piece``'s pin, beyond what it leaves unread of the
    family's (:data:`UNREAD`): paths another piece does read over it."""
    unread: set[str] = set()
    if piece == WATCH_PIECE and name != "regressed":
        unread |= _ONLY_THE_WATCH_READS
    # only a frontier prices a result from its usage rows where a result's own cost is recorded
    if name in ("scaled", "scaled_two_aspects", "toyhost") and piece != _FRONTIERS:
        unread.add("usage[].cost_usd")
    if name == "courierhost" and piece in (WATCH_PIECE, _PIVOTS):
        unread.add("claim_cut")
    if name == "courierhost" and piece == _HISTORIES:
        unread |= {"judge_cannot_tell", "judge_cannot_tell_boundary", "test_case_id"}
    return frozenset(unread)


def pinned_read(family: str, name: str, part: str) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """``family``'s pin for its ``part``, and what that part must read over the campaign ``name``: the attribute paths
    and the judge prose."""
    pinned, prose = PINNED[family], prose_pins(PROSE_SITES[family])
    unread = UNREAD[family].get(name, frozenset())
    prose_unread = PROSE_UNREAD[family].get(name, frozenset())
    if family == "aggregates":
        pinned, prose = pinned - PIECE_LEAVES[part], PIECE_PROSE[part]
        unread |= piece_unread(name, part)
        if name == "courierhost" and part == _HISTORIES:
            prose_unread |= {_JUDGED}
    return pinned, pinned - unread, prose - prose_unread


class TestTheRecorderRecordsWhatIsReadAndChangesNothing:
    """The recorder's own contract, on one stored result: each read is recorded at its path, a truth test of prose apart
    from a read of its text, a whole-object read by its operation, and nothing outside a recording block."""

    def test_each_read_is_recorded_at_its_path(self) -> None:
        storage, _ = memory_storage()
        stored = make_eval_result(
            id="r-1",
            judge_reasoning="the reply cites the refund window",
            transcript_score=RubricScore(
                dim=TRANSCRIPT_DIM_ID, score=4, scale="ordinal", axis="capability", reasoning="courteous throughout"
            ),
        )
        storage.save_eval_result(stored)

        with recording_results():
            (result,) = storage.query_eval_results(stored.scope_id)
            outside = result.eval_run_id
            with recording() as access:
                score = result.rubric_scores[0].score
                narrated = "narrated" if result.judge_reasoning else "silent"
                words = result.judge_reasoning.split()
                transcript = result.transcript_score
                assert transcript is not None
                reason = transcript.reasoning.upper()
                dumped = result.model_dump()
                copied = result.model_copy()
                copied_case = copied.test_case_id

        assert isinstance(result, EvalResult)
        assert (outside, score, narrated, words[0], reason, copied_case) == (
            stored.eval_run_id,
            4,
            "narrated",
            "the",
            "COURTEOUS THROUGHOUT",
            stored.test_case_id,
        )
        assert dumped == stored.model_dump()
        assert access.paths == {
            "rubric_scores",
            "rubric_scores[].score",
            "bool(judge_reasoning)",
            "judge_reasoning",
            "transcript_score",
            "transcript_score.reasoning",
            "model_dump()",
            "model_copy()",
            "test_case_id",
        }, "eval_run_id was read before the block opened, so it is not one of the block's reads"
        assert set(access.whole_object_reads()) == {"model_dump()", "model_copy()"}
        assert {path: set(by_site) for path, by_site in access.prose.items()} == {
            "bool(judge_reasoning)": {next(iter(access.sites["bool(judge_reasoning)"]))},
            "judge_reasoning": {next(iter(access.sites["judge_reasoning"]))},
            "transcript_score.reasoning": {next(iter(access.sites["transcript_score.reasoning"]))},
        }
        assert all(reads.results == {"r-1"} for by_site in access.prose.values() for reads in by_site.values())
        assert all(
            site.startswith("test_result_reading_fields.py:") for sites in access.sites.values() for site in sites
        )

    def test_a_recorded_model_compares_and_prints_as_the_model_it_records(self) -> None:
        """Equal to an equal unrecorded model, and to an equal one recorded at another path, both ways round; unequal
        to an unequal one; printed under its own class's name. Each recorded path is a class of its own, and both
        pydantic's equality and the core shapes' require one class on both sides."""
        sent = ClientRequestSettings(max_tokens=1024, reasoning_effort="high", reasoning_max_tokens=None)
        other = ClientRequestSettings(max_tokens=2048, reasoning_effort="high", reasoning_max_tokens=None)
        storage, _ = memory_storage()
        stored = make_eval_result(
            id="r-1",
            rubric_scores=[
                RubricScore(
                    dim="conversation.tone", score=4, scale="ordinal", axis="capability", judge_sent_settings=sent
                )
            ],
            transcript_score=RubricScore(
                dim=TRANSCRIPT_DIM_ID, score=4, scale="ordinal", axis="capability", judge_sent_settings=sent
            ),
        )
        storage.save_eval_result(stored)

        with recording_results():
            (result,) = storage.query_eval_results(stored.scope_id)
        transcript = result.transcript_score
        assert transcript is not None
        at_transcript = transcript.judge_sent_settings
        at_rubric = result.rubric_scores[0].judge_sent_settings
        assert at_transcript is not None and at_rubric is not None

        assert type(at_transcript) is not type(at_rubric) and type(at_transcript) is not ClientRequestSettings
        assert at_transcript == sent and sent == at_transcript and not at_transcript != sent
        assert at_transcript == at_rubric and at_rubric == at_transcript
        assert at_transcript != other and other != at_transcript
        assert at_transcript != transcript and transcript != at_transcript, "a model of another class is unequal"
        assert result == stored and stored == result
        assert repr(at_transcript) == repr(sent) and str(at_transcript) == str(sent)
        assert repr(result).startswith("EvalResult(")

    def test_a_result_read_outside_the_recorder_is_the_stored_class(self) -> None:
        storage, _ = memory_storage()
        storage.save_eval_result(make_eval_result(id="r-1"))

        (result,) = storage.query_eval_results("uni-1")

        assert type(result) is EvalResult


@pytest.mark.parametrize(
    ("family", "name", "part"),
    READS,
    ids=["-".join(filter(None, (family, name, part))) for family, name, part in READS],
)
def test_each_family_reads_exactly_its_pinned_attributes(family: str, name: str, part: str) -> None:
    """Over each campaign a family reads exactly its pinned set less what that campaign leaves unread
    (:data:`UNREAD`), so over its campaigns together it reads exactly its pinned set; its judge prose only where
    pinned; and (the bundle) its trials section reads the prose of the trials it lists and of no other result (at most
    ``MAX_TRIALS`` per aspect, never the whole campaign). The bundle family is held to all of this in each of its
    parts (:data:`BUNDLE_PARTS`), and each aggregates piece to its own pin (:data:`PIECE_LEAVES`)."""
    measurement = measured(family, name, part)
    read = measurement.access.paths
    pinned, expected, expected_prose = pinned_read(family, name, part)

    assert not measurement.moved, f"the recorder moved {family}'s output over {name}"
    if name == "regressed":
        assert measurement.regressed_steps > 0, "the regression watch was never checked on a regressed step"
    problems = [
        f"{family} reads {path} over {name}, outside its pinned set, at "
        f"{', '.join(sorted(measurement.access.sites[path]))}: the reading must carry it, and the pin add it, "
        "deliberately"
        for path in sorted(read - pinned)
    ]
    problems += [
        f"{family} reads {path} over {name}, pinned as unread there (UNREAD), at "
        f"{', '.join(sorted(measurement.access.sites[path]))}"
        for path in sorted((read & pinned) - expected)
    ]
    problems += [
        f"{family} no longer reads {path} over {name}: unpin it there (UNREAD), or from the family if no campaign "
        "reads it, so the reading carries nothing it need not"
        for path in sorted(expected - read)
    ]
    prose = frozenset(
        f"{path} at {_where(site)}" for path, by_site in measurement.access.prose.items() for site in by_site
    )
    problems += [
        f"{family} reads judge prose {pin} over {name}, unpinned there" for pin in sorted(prose - expected_prose)
    ]
    problems += [
        f"{family} no longer reads judge prose {pin} over {name}: unpin it there (PROSE_UNREAD), or from the family"
        for pin in sorted(expected_prose - prose)
    ]
    if measurement.listed_trials is not None:
        listed = measurement.listed_trials
        if not listed:
            problems.append(f"{name}'s bundle lists no trial, so its trials section's prose reads check nothing")
        for path, by_site in measurement.access.prose.items():
            for site, reads in by_site.items():
                if _where(site).startswith("analysis/bundle/trials.py ") and not reads.results <= listed:
                    problems.append(f"{name}: {path} read at {site} of {len(reads.results - listed)} unlisted results")
    assert not problems, "\n".join(problems)


def test_the_aggregates_pieces_add_up_to_the_family_s_pin() -> None:
    """The pieces' pins together are the family's, so a path or prose site no piece reads cannot stay pinned; and each
    piece's pin is read by some campaign the piece is read over, so no piece claims a read it never makes."""
    assert set(PIECE_LEAVES) == set(PIECE_PROSE) == set(AGGREGATE_PIECES)
    assert all(leaves <= PINNED["aggregates"] for leaves in PIECE_LEAVES.values())
    pins = {piece: PINNED["aggregates"] - PIECE_LEAVES[piece] for piece in AGGREGATE_PIECES}

    assert frozenset().union(*pins.values()) == PINNED["aggregates"]
    assert frozenset().union(*PIECE_PROSE.values()) == prose_pins(PROSE_SITES["aggregates"])
    for piece in AGGREGATE_PIECES:
        over = [
            pinned_read(family, name, part) for family, name, part in READS if (family, part) == ("aggregates", piece)
        ]
        assert frozenset().union(*(expected for _, expected, _ in over)) == pins[piece], piece
        assert frozenset().union(*(prose for _, _, prose in over)) == PIECE_PROSE[piece], piece


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_every_pin_is_read_by_some_campaign(family: str) -> None:
    """A path, or a prose site, unread by every campaign is a pin the reading need not carry: the unread tables name only
    what each campaign leaves out of what some other campaign reads."""
    _, names = FAMILIES[family]
    never = frozenset.intersection(*(UNREAD[family].get(name, frozenset()) for name in names))

    never_prose = frozenset.intersection(*(PROSE_UNREAD[family].get(name, frozenset()) for name in names))

    assert not never, f"{family}: pinned but unread by every campaign: {sorted(never)}"
    assert not never_prose, f"{family}: prose pinned but read by no campaign: {sorted(never_prose)}"
    assert set(UNREAD[family]) <= set(names) and set(PROSE_UNREAD[family]) <= set(names)
    assert all(paths <= PINNED[family] for paths in UNREAD[family].values())
    assert all(pins <= prose_pins(PROSE_SITES[family]) for pins in PROSE_UNREAD[family].values())
