"""Bar verdicts on scheduled runs: a completed slot read against its behaviour's registered bars over its window.

Driven through the ticker over the toy host's operations host and store: a schedule's earlier completed slots are
stored settled, its latest is stored launched with its launch completed, and one tick settles it and reads its bars.
Each test is one design line of the schedule's bars: the window and its default, the refusals where a schedule is
written, the window ending at the slot and starting at its latest boundary, each arm read alone, the reading on the
frozen cases, a short window, a judged bar on uncalibrated judges, what is delivered and what is not, and the bar
seeded from the window. The last pins the reading's power and false-alarm rate by seeded simulation.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from threetears.evals.actions import eval_catalogue, standard_tools
from threetears.evals.analysis.contention import CONCURRENT, EXECUTION_MODE
from threetears.evals.analysis.frozen_cases import frozen_case_reading
from threetears.evals.analysis.stats import bar_seed, interval_clears, proportion_interval, wilson_interval
from threetears.evals.kernel import (
    JUDGE_KIND,
    EvalStorage,
    JudgeCaseLabel,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.judge_cases import JudgeTrial, judge_criterion_digest
from threetears.evals.kernel.metrics import FRONTIER_RANKING_MEASURE
from threetears.evals.kernel.host import Bar, BarRegistrationError, BarRegistry
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.ops import (
    BarProposals,
    CaseSetMint,
    JudgeProfilesRecord,
    OpsHost,
    ScheduleOutcome,
    ScheduleSink,
    ScheduleTicker,
    bars_propose,
    case_set_mint,
    judge_profiles_record,
    schedule_create,
    schedule_update,
)
from threetears.evals.run import EvalLaunch
from threetears.evals.schema import (
    DEFAULT_JUDGE_TEMPERATURE,
    EvalResult,
    EvalRun,
    EvalSchedule,
    EvalScheduleFire,
    LatencyMetrics,
    RoleUsage,
    RubricDim,
    RubricScore,
    ScheduleBars,
    ScheduleCadence,
    ScheduleDeclaration,
    ScheduledLaunch,
)
from threetears.evals.schema.reading_states import StateOf
from threetears.evals.schema.schedule import schedule_doc_id
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_eval_result, make_eval_run, make_template
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_JUDGED_DIMENSION, TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template, toyhost_test_cases
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, ops_fixture

_ENV = "prod"
_SCOPE = "uni-1"
_BEHAVIOR = "extract_invoice_fields"
_TEMPLATE = toyhost_template()
_CASES = [f"c{index}" for index in range(10)]
_TONE = "conversation.tone"
#: The latest slot's day: the tick comes on it, after its launch completed.
_LAST_DAY = datetime(2026, 11, 29, tzinfo=UTC)

_ACCURACY = Bar(
    behavior=_BEHAVIOR,
    measure="field_accuracy",
    threshold=0.7,
    higher_is_better=True,
    rationale="below this the manual-review queue costs more than the pipeline saves",
)
_STRIPPED = Bar(
    behavior=_BEHAVIOR,
    measure="fields_stripped",
    threshold=1.0,
    higher_is_better=False,
    rationale="a validator that drops a field a document loses it",
)
_TONE_BAR = Bar(
    behavior=_BEHAVIOR,
    measure=_TONE,
    threshold=3.0,
    higher_is_better=True,
    rationale="a curt reply costs the customer",
    judged=True,
)

#: The judge a stored profile calibrates on the layout criterion, at the default temperature.
_JUDGE = "judge/model-a"

#: The layout criterion the schedule's template words and the judge's profile froze.
_LAYOUT = RubricDim(
    name=TOYHOST_JUDGED_DIMENSION,
    description="The extracted record keeps the invoice's layout: fields in their sections, in order.",
    scale="ordinal",
)

_LAYOUT_BAR = Bar(
    behavior=_BEHAVIOR,
    measure=TOYHOST_JUDGED_DIMENSION,
    threshold=3.0,
    higher_is_better=True,
    rationale="a record out of layout is re-keyed by hand",
    judged=True,
)

_PASS_K = Bar(
    behavior=_BEHAVIOR,
    measure=FRONTIER_RANKING_MEASURE,
    threshold=0.5,
    higher_is_better=True,
    rationale="half the documents must come out right on every attempt",
)

_MONITORING = TOYHOST_LAUNCH_SETTINGS.model_copy(
    update={
        "monitoring_max_cost_usd": 1.0,
        "monitoring_day_cap_usd": 2.0,
        "monitoring_max_cases": 10,
        "monitoring_max_k_runs": 3,
        "monitoring_max_arms": 2,
    }
)


class _Clock:
    """The store's clock, moved by the test."""

    def __init__(self, at: datetime) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at


class _Outcomes(ScheduleSink):
    """Keeps every outcome it is handed."""

    def __init__(self) -> None:
        self.outcomes: list[ScheduleOutcome] = []

    async def __call__(self, outcome: ScheduleOutcome) -> None:
        self.outcomes.append(outcome)


def _profile(*bars: Bar) -> HostProfile:
    return replace(toyhost_profile(), bars=BarRegistry(bars))


def _host(profile: HostProfile, clock: _Clock | None = None, store: InMemoryDocumentStore | None = None) -> OpsHost:
    def built() -> OpsHost:
        fixture = ops_fixture(generation=False, settings=_MONITORING, clock=clock, profile=profile, store=store)
        storage = fixture.host.eval_host.storage
        for case in toyhost_test_cases(_TEMPLATE):
            storage.save_test_case(case)
        case_set_mint(
            fixture.host.eval_host,
            CaseSetMint(
                case_set="monitor",
                template_id=_TEMPLATE.id,
                test_case_ids=[case.id for case in toyhost_test_cases(_TEMPLATE)][:3],
            ),
            TOYHOST_SCOPE,
        )
        return fixture.host

    return off_loop(built)


def _declaration(bars: ScheduleBars, *, k_runs: int = 1) -> ScheduleDeclaration:
    return ScheduleDeclaration(
        name="nightly",
        launch=ScheduledLaunch(
            template_id=_TEMPLATE.id,
            subject_id=TOYHOST_SUBJECT.subject_id,
            models=[RUN_MODELS[0]],
            k_runs=k_runs,
            case_set_name="monitor",
            case_set_version=1,
            max_cost_usd=1.0,
            max_metered_calls=10,
        ),
        cadence=ScheduleCadence(kind="daily", at="06:00", time_zone="UTC"),
        environment=_ENV,
        bars=bars,
    )


@dataclass(frozen=True)
class _Slot:
    """One stored completed slot: each arm's field accuracy per case, and the boundary it landed across."""

    passed: int
    boundary: tuple[str, ...] = ()
    other_arm_passed: int | None = None
    faulted: int = 0
    #: How many of its last cases nothing recorded the field accuracy of.
    unread: int = 0
    #: How many of its last cases the candidate failed, with nothing read of them.
    failed: int = 0
    missed: bool = False
    #: The judged dimension's score on every case, served by the profiled judge; None scores the default tone alone.
    layout: tuple[int, int] | None = None
    #: The model its candidate's calls were answered by, as the provider named it; None records no answering call.
    served: str | None = None


def _results(
    run: EvalRun,
    passed: int,
    *,
    model: str,
    faulted: int,
    unread: int = 0,
    failed: int = 0,
    layout: tuple[int, int] | None = None,
    served: str | None = None,
) -> list[EvalResult]:
    """One result per case: the first ``passed`` cases right, the rest wrong; the last ``faulted`` faulted, the last
    ``unread`` with no field accuracy recorded, and the last ``failed`` refused with nothing read. With ``layout``, each case is also scored on the judged layout dimension by the profiled judge, the two scores in
    turn."""
    return [
        make_eval_result(
            id=f"{run.id}-{case}",
            eval_run_id=run.id,
            scope_id=_SCOPE,
            test_case_id=case,
            model=model,
            host_measures={}
            if index >= len(_CASES) - failed
            else {"fields_stripped": 0.0}
            | ({} if index >= len(_CASES) - unread else {"field_accuracy": 1.0 if index < passed else 0.0}),
            rubric_scores=[RubricScore(dim=_TONE, score=4, scale="ordinal", axis="capability", judge_temperature=0.0)]
            if layout is None
            else [
                RubricScore(
                    dim=TOYHOST_JUDGED_DIMENSION,
                    score=layout[index % 2],
                    scale="ordinal",
                    axis="capability",
                    served_model=_JUDGE,
                    judge_temperature=DEFAULT_JUDGE_TEMPERATURE,
                )
            ],
            infra_error="the rig dropped the document" if index >= len(_CASES) - faulted else None,
            candidate_error="the model refused" if index >= len(_CASES) - failed else None,
            usage=[] if served is None else [RoleUsage(role="candidate", model=model, served_model=served)],
        )
        for index, case in enumerate(_CASES)
    ]


def _store_window(
    storage: EvalStorage, schedule: EvalSchedule, slots: Sequence[_Slot], *, template_id: str = "tpl-1"
) -> None:
    """Each slot on its own day ending at ``_LAST_DAY``: every one settled completed (or missed) but the last, which is
    launched with its launch completed, so the next tick settles it."""
    base: dict[str, Any] = dict(scope_id=_SCOPE, schedule_id=schedule.id, schedule_version=1)
    for index, slot in enumerate(slots):
        day = (_LAST_DAY - timedelta(days=len(slots) - 1 - index)).date().isoformat()
        at = f"{day}T06:00:00+00:00"
        if slot.missed:
            storage.save_schedule_fire(
                EvalScheduleFire(
                    id=f"{schedule.id}:daily:{day}",
                    slot=f"daily:{day}",
                    due_at=at,
                    decided_at=at,
                    day=day,
                    state="settled",
                    outcome="missed",
                    reason="no tick came while it was due",
                    settled_at=at,
                    **base,
                )
            )
            continue
        arms = [("sonnet", slot.passed)] + (
            [("haiku", slot.other_arm_passed)] if slot.other_arm_passed is not None else []
        )
        run_ids = []
        for model, passed in arms:
            run = make_eval_run(
                id=f"run-{day}-{model}",
                scope_id=_SCOPE,
                test_case_ids=_CASES,
                status="completed",
                candidate_model=model,
                template_id=template_id,
                launch_group_id=f"launch-{day}",
                created_at=at,
            )
            storage.save_eval_run(run)
            for result in _results(
                run,
                passed,
                model=model,
                faulted=slot.faulted,
                unread=slot.unread,
                failed=slot.failed,
                layout=slot.layout,
                served=slot.served,
            ):
                storage.save_eval_result(result)
            run_ids.append(run.id)
        last = index == len(slots) - 1
        if last:
            storage.save_job_record(
                EvalLaunch(
                    id=f"launch-{day}",
                    scope_id=_SCOPE,
                    template_id="tpl-1",
                    subject_id="s-1",
                    models=[model for model, _ in arms],
                    k_runs=1,
                    n_variations=0,
                    run_ids=run_ids,
                    outcome="completed",
                    ended_at=f"{day}T06:30:00+00:00",
                ).to_dict(),
                if_match=None,
                create_only=True,
            )
        storage.save_schedule_fire(
            EvalScheduleFire(
                id=f"{schedule.id}:daily:{day}",
                slot=f"daily:{day}",
                due_at=at,
                decided_at=at,
                day=day,
                state="launched" if last else "settled",
                outcome=None if last else "completed",
                launch_id=f"launch-{day}",
                run_ids=[] if last else run_ids,
                boundary=list(slot.boundary),
                settled_at=None if last else f"{day}T07:00:00+00:00",
                **base,
            )
        )


def _stored_schedule(storage: EvalStorage, bars: ScheduleBars, *, k_runs: int = 1) -> EvalSchedule:
    at = "2026-11-01T05:00:00+00:00"
    declaration = _declaration(bars, k_runs=k_runs)
    schedule = EvalSchedule(
        id=schedule_doc_id(declaration.name),
        scope_id=_SCOPE,
        version=1,
        declaration=declaration,
        active_since=at,
        created_by="ops",
        created_at=at,
        updated_at=at,
    )
    storage.save_schedule(schedule, create_only=True)
    return schedule


def _settled(
    slots: Sequence[_Slot],
    *,
    bars: ScheduleBars,
    profile: HostProfile,
    store: InMemoryDocumentStore | None = None,
    profiled_judge: bool = False,
) -> tuple[OpsHost, list[ScheduleOutcome]]:
    """Store a schedule and its window, tick once as its latest slot's launch has completed, and return what the
    host's sink heard. With ``profiled_judge``, the runs are judged against a stored template whose layout criterion
    the judge's stored profile calibrates."""
    clock = _Clock(_LAST_DAY.replace(hour=6, minute=40))
    host = _host(profile, clock, store)
    storage = host.eval_host.storage
    schedule = off_loop(_stored_schedule, storage, bars)
    template_id = "tpl-1"
    if profiled_judge:
        template_id = off_loop(_profiled_judge, host)
    off_loop(_store_window, storage, schedule, slots, template_id=template_id)
    if isinstance(store, _ResultReadsFail):
        store.armed = True
    outcomes = _Outcomes()
    ticker = ScheduleTicker(host=host, environment=_ENV, scope_ids=[_SCOPE], outcomes=outcomes)
    asyncio.run(ticker.tick())
    return host, outcomes.outcomes


_GATED = ScheduleBars(fail_on=["missed", "undecided-bar"], behavior=_BEHAVIOR, window=3)


def _profiled_judge(host: OpsHost) -> str:
    """A template wording the layout criterion, and a stored profile calibrating ``_JUDGE`` on it from a judge
    campaign of thirty frozen cases its labels agree on; returns the template's id."""
    storage = host.eval_host.storage
    template = make_template(
        id="tpl-layout",
        scope_id=_SCOPE,
        rubric=[_LAYOUT],
        created_at="2026-03-01T00:00:00+00:00",
        updated_at="2026-03-01T00:00:00+00:00",
    )
    storage.save_template(template)
    cases = 30
    run = make_eval_run(
        id="judge-arm",
        scope_id=_SCOPE,
        template_id="judge-template",
        candidate_kind=JUDGE_KIND,
        candidate_model=_JUDGE,
        k_runs=2,
        test_case_ids=[f"jc-{case}" for case in range(cases)],
        status="completed",
    )
    storage.save_eval_run(run)
    digest = judge_criterion_digest(TOYHOST_JUDGED_DIMENSION, "ordinal", _LAYOUT)
    for case in range(cases):
        label = 2 + case % 4
        trial = JudgeTrial(
            test_case_id=f"jc-{case}",
            dim=TOYHOST_JUDGED_DIMENSION,
            scale="ordinal",
            axis="capability",
            criterion_digest=digest,
            case_digest=f"digest-{case}",
            source_result_id=f"src-{case}",
            labels=[JudgeCaseLabel(rater="ana", score=label, reason="read it", rating_id=f"rating-{case}")],
            outcome="scored",
            score=label,
            reasoning="read against the invoice",
            served_model=_JUDGE,
            judge_temperature=DEFAULT_JUDGE_TEMPERATURE,
        ).model_dump(mode="json")
        for repeat in (1, 2):
            storage.save_eval_result(
                make_eval_result(
                    id=f"trial-{case}-{repeat}",
                    scope_id=_SCOPE,
                    eval_run_id=run.id,
                    test_case_id=f"jc-{case}",
                    k_iteration=repeat,
                    candidate_kind=JUDGE_KIND,
                    model=_JUDGE,
                    rubric_scores=[],
                    goal_state_outcomes=[],
                    kind_payload=trial,
                    scored_at=f"2026-10-0{repeat}T12:00:00+00:00",
                )
            )
    judge_profiles_record(host.eval_host, JudgeProfilesRecord(judge_run_ids=[run.id]), _SCOPE)
    return template.id


class _ResultReadsFail(InMemoryDocumentStore):
    """Fails every read of results once armed, as a store that drops them."""

    armed = False

    def iter_narrowed(
        self,
        doc_type: str,
        scope_id: str,
        *,
        exclude: Sequence[str] = (),
        exclude_in_items: Mapping[str, Sequence[str]] = {},
        field_in: Mapping[str, Sequence[Any]] | None = None,
        **field_eq: Any,
    ) -> Iterator[dict[str, Any]]:
        if doc_type == "eval_result" and self.armed:
            raise StorageError("the store dropped the read")
        return super().iter_narrowed(
            doc_type, scope_id, exclude=exclude, exclude_in_items=exclude_in_items, field_in=field_in, **field_eq
        )


# --- the declaration --------------------------------------------------------------------------------------------


def test_a_window_left_unstated_pools_fourteen_runs_over_the_repeats_and_never_fewer_than_two() -> None:
    assert ScheduleBars().window_for(1) == 14
    assert ScheduleBars().window_for(3) == 5
    assert ScheduleBars().window_for(20) == 2
    assert ScheduleBars(window=4).window_for(3) == 4
    assert ScheduleBars(window=1).window_for(3) == 2, "a stored window under 2 pools the fewest a window can"


@pytest.mark.parametrize(
    ("bars", "words"),
    [
        (ScheduleBars(fail_on=["missed", "regressed"], behavior=_BEHAVIOR), "['regressed'], which no bar verdict is"),
        (ScheduleBars(fail_on=["missed"]), "names no behaviour whose bars they are held to"),
        (ScheduleBars(fail_on=["missed"], behavior="summarise"), "registers no bar for behaviour 'summarise'"),
        (ScheduleBars(behavior=_BEHAVIOR, window=1), "a window pools at least 2"),
        (ScheduleBars(behavior=""), "names a blank behaviour for its bars"),
        (ScheduleBars(fail_on=["missed"], behavior=" "), "names a blank behaviour for its bars"),
    ],
)
def test_bars_a_tick_could_never_read_are_refused_where_a_schedule_is_written(bars: ScheduleBars, words: str) -> None:
    host = _host(_profile(_ACCURACY))

    with pytest.raises(ValidationFailedError) as refused:
        asyncio.run(schedule_create(host, _declaration(bars), TOYHOST_SCOPE, created_by="ops"))

    assert words in str(refused.value)


def test_no_registered_bar_can_be_on_pass_k_which_only_a_frontier_reads() -> None:
    """Why a schedule needs no rule of its own for a bar on pass^k: a host cannot register one."""
    with pytest.raises(BarRegistrationError, match="pass_hat_k names a measure this host does not declare"):
        _profile(_PASS_K)


def test_a_schedule_s_bars_are_stored_round_trip_and_an_edit_is_refused_as_a_create_is() -> None:
    host = _host(_profile(_ACCURACY))
    created = asyncio.run(schedule_create(host, _declaration(_GATED), TOYHOST_SCOPE, created_by="ops"))

    stored = EvalSchedule.from_dict(created.to_dict())

    assert stored.declaration.bars == _GATED
    with pytest.raises(ValidationFailedError, match="no bar verdict is"):
        asyncio.run(
            schedule_update(
                host,
                _declaration(ScheduleBars(fail_on=["late"], behavior=_BEHAVIOR)),
                TOYHOST_SCOPE,
                version=created.version,
            )
        )


@pytest.mark.parametrize(
    ("stored", "refused", "unproposed"),
    [
        ({"window": 1}, "a window pools at least 2", "has no completed run"),
        ({"behavior": ""}, "names a blank behaviour", "names no behaviour for its bars"),
    ],
)
def test_a_schedule_stored_with_bars_no_write_takes_still_reads_and_is_refused_at_its_next_write(
    stored: dict[str, Any], refused: str, unproposed: str
) -> None:
    """One schedule the store cannot read leaves every schedule of its scope unticked, so what a write refuses, a read
    takes: the schedule lists and ticks, and an edit that keeps the figure is refused by name."""
    store = InMemoryDocumentStore()
    host = _host(_profile(_ACCURACY), _Clock(_LAST_DAY.replace(hour=6, minute=40)), store)
    created = asyncio.run(schedule_create(host, _declaration(_GATED), TOYHOST_SCOPE, created_by="ops"))
    document = created.to_dict()
    document["declaration"]["bars"] |= stored
    off_loop(store.upsert, document)

    read, _ = off_loop(host.eval_host.storage.load_schedule_with_etag, created.id, TOYHOST_SCOPE)

    assert read is not None and read.to_dict()["declaration"]["bars"] == document["declaration"]["bars"]
    outcomes = _Outcomes()
    ticker = ScheduleTicker(host=host, environment=_ENV, scope_ids=[TOYHOST_SCOPE], outcomes=outcomes)
    assert asyncio.run(ticker.tick()).unread == []
    with pytest.raises(ValidationFailedError, match=refused):
        asyncio.run(schedule_update(host, read.declaration, TOYHOST_SCOPE, version=read.version))
    with pytest.raises(ValidationFailedError, match=unproposed):
        bars_propose(host.eval_host, None, TOYHOST_SCOPE, schedule="nightly")


def test_a_schedule_stating_no_bars_reads_none() -> None:
    _, outcomes = _settled([_Slot(passed=1)] * 3, bars=ScheduleBars(), profile=_profile(_ACCURACY))

    assert outcomes == []


# --- the window and the reading ----------------------------------------------------------------------------------


def test_a_missed_bar_is_handed_on_with_its_bar_reading_and_window_of_the_newest_runs() -> None:
    """An older, perfect slot is outside the newest three; the three read 4 of 10 cases right each."""
    host, outcomes = _settled(
        [_Slot(passed=10), _Slot(passed=4), _Slot(passed=4), _Slot(passed=4)],
        bars=_GATED,
        profile=_profile(_ACCURACY),
    )

    (outcome,) = outcomes
    assert outcome.outcome == "bars" and outcome.slot == "daily:2026-11-29"
    (verdict,) = outcome.bars
    assert (verdict.behavior, verdict.measure, verdict.threshold, verdict.direction, verdict.margin) == (
        _BEHAVIOR,
        "field_accuracy",
        0.7,
        "higher_is_better",
        None,
    )
    assert verdict.variant_key and (verdict.decision, verdict.state) == ("missed", None) and verdict.n == 30
    assert verdict.value == pytest.approx(0.4)
    assert verdict.window_run_ids == [
        "run-2026-11-27-sonnet",
        "run-2026-11-28-sonnet",
        "run-2026-11-29-sonnet",
    ]
    assert (verdict.window_runs, verdict.window_size) == (3, 3)
    assert "wholly on the bad side of 0.7" in verdict.reason
    assert "over the window of 3 of 3 completed runs since daily:2026-11-27" in outcome.reason


def test_the_frozen_case_reading_is_wilson_on_the_pooled_results_never_clustered_by_case() -> None:
    """The same four cases pass on every run: clustered by case the interval would be far wider."""
    _, outcomes = _settled([_Slot(passed=4)] * 3, bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert (verdict.ci_low, verdict.ci_high) == wilson_interval(12, 30)
    clustered = proportion_interval([index < 4 for _ in range(3) for index in range(10)], _CASES * 3)
    assert verdict.ci_low is not None and verdict.ci_high is not None
    assert clustered is not None and clustered[1] - clustered[0] > 1.5 * (verdict.ci_high - verdict.ci_low)


def test_a_faulted_result_is_left_out_of_a_bar_as_the_assembly_leaves_it_out() -> None:
    _, outcomes = _settled([_Slot(passed=4, faulted=1)] * 3, bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert verdict.n == 27 and verdict.value == pytest.approx(12 / 27)


def test_results_the_measure_was_not_read_on_are_counted_at_both_ends_before_a_bar_is_cleared() -> None:
    """Every result it was read on is right, and twelve of thirty were not read: under the bar had each been wrong."""
    slots = [_Slot(passed=10), _Slot(passed=4, unread=6), _Slot(passed=4, unread=6)]
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert (verdict.n, verdict.value, verdict.decision) == (18, 1.0, "undecided")
    assert verdict.ci_low is not None and verdict.ci_low < 0.6
    assert verdict.reason.endswith("straddles 0.7 (12 trials were not read on it, counted at both ends)")


def test_a_document_the_model_refused_is_counted_at_both_ends_of_a_bar_and_left_out_where_nothing_bounds_it() -> None:
    """Twelve of thirty refused, every other read right: nothing says how the refused ones would have come out, and the
    fields stripped, a count with no range, say how many they are read without, though the bar is missed."""
    slots = [_Slot(passed=10), _Slot(passed=4, failed=6), _Slot(passed=4, failed=6)]
    none_allowed = replace(_STRIPPED, threshold=-1.0)
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY, none_allowed))

    accuracy, stripped = outcomes[0].bars
    assert (accuracy.n, accuracy.value, accuracy.decision) == (18, 1.0, "undecided")
    assert accuracy.reason.endswith("straddles 0.7 (12 trials were not read on it, counted at both ends)")
    assert (stripped.n, stripped.decision) == (18, "missed")
    left_out = "(12 trials were not read on it and are left out, since the measure declares no range)"
    assert stripped.reason.endswith(f"wholly on the bad side of -1 {left_out}")


def test_the_documents_a_model_refuses_in_every_slot_are_counted_at_both_ends_of_a_bar() -> None:
    """The same six of ten refused every time, so no run of the window read them: the bar cleared on the other four."""
    _, outcomes = _settled([_Slot(passed=4, failed=6)] * 3, bars=_GATED, profile=_profile(_ACCURACY, _STRIPPED))

    accuracy, stripped = outcomes[0].bars
    assert (accuracy.n, accuracy.value, accuracy.decision) == (12, 1.0, "undecided")
    assert accuracy.reason.endswith("straddles 0.7 (18 trials were not read on it, counted at both ends)")
    assert (stripped.n, stripped.decision) == (12, "undecided")
    assert "wholly on the good side of 1 only over the trials that were read (18 trials were not read on it" in (
        stripped.reason
    )
    assert stripped.reason.endswith("; all of them failed, so declare a range on the measure to have them counted)")


def test_documents_a_slot_answered_without_the_measure_are_not_counted_on_it_where_later_slots_refuse_them() -> None:
    """The first slot answered six documents and read no accuracy of them, so the measure is not about them."""
    slots = [_Slot(passed=4, unread=6), _Slot(passed=4, failed=6), _Slot(passed=4, failed=6)]
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY))

    assert outcomes == [], "the bar cleared, and hands on nothing"


def test_the_window_is_prepared_as_the_assembly_prepares_a_campaign_then_each_result_read_as_its_own_case() -> None:
    """A classifier's refusal on a classified case is a miss, latency read side by side is withheld, and every result
    and score row the bar reading counts a case by carries the result's own id."""
    run = make_eval_run(id="r0", scope_id=_SCOPE, status="completed")
    classified = [
        make_eval_result(
            id=f"r0-{case}",
            eval_run_id="r0",
            scope_id=_SCOPE,
            test_case_id=case,
            host_measures={"match": True},
            covariates={EXECUTION_MODE: CONCURRENT},
            latency=LatencyMetrics(total_ms=900.0),
        )
        for case in ("c0", "c1")
    ]
    refused = make_eval_result(
        id="r0-again", eval_run_id="r0", scope_id=_SCOPE, test_case_id="c0", candidate_error="refused", host_measures={}
    )

    reading = frozen_case_reading([run], [*classified, refused], profile=_profile(_ACCURACY))

    ((_, members),) = reading.results_by_cell.items()
    by_id = {result.id: result for result in members}
    assert by_id["r0-again"].host_measures == {"match": False}, "a refusal on a classified case is a miss"
    for result in classified:
        latency = by_id[result.id].latency
        assert latency is None or latency.total_ms is None, "latency read side by side is withheld"
    assert all(result.test_case_id == result.id for result in members)
    assert reading.records and all(record.test_case_id == record.result_id for record in reading.records)


def test_the_window_starts_at_the_latest_boundary_and_a_short_one_decides_no_bar() -> None:
    """The middle slot landed across a moved judge: the window is it and the latest, two of three, and even the bar
    the two would clear reads undecided."""
    _, outcomes = _settled(
        [_Slot(passed=0), _Slot(passed=10, boundary=("judge_model",)), _Slot(passed=10)],
        bars=_GATED,
        profile=_profile(_ACCURACY, _STRIPPED),
    )

    (outcome,) = outcomes
    assert [(verdict.measure, verdict.decision) for verdict in outcome.bars] == [
        ("field_accuracy", "undecided"),
        ("fields_stripped", "undecided"),
    ]
    assert all("2 of 3 runs since daily:2026-11-28" in verdict.reason for verdict in outcome.bars)
    assert outcome.bars[0].window_run_ids == ["run-2026-11-28-sonnet", "run-2026-11-29-sonnet"]


def test_a_schedule_s_first_completed_run_reads_one_of_its_window() -> None:
    _, outcomes = _settled([_Slot(passed=10)], bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert verdict.decision == "undecided" and "1 of 3 runs since daily:2026-11-29" in verdict.reason


def test_each_arm_is_read_on_its_own() -> None:
    _, outcomes = _settled(
        [_Slot(passed=10, other_arm_passed=3)] * 3,
        bars=ScheduleBars(fail_on=["missed"], behavior=_BEHAVIOR, window=3),
        profile=_profile(_ACCURACY),
    )

    (outcome,) = outcomes
    (verdict,) = outcome.bars
    assert verdict.decision == "missed" and verdict.value == pytest.approx(0.3)
    assert verdict.window_run_ids == [f"run-2026-11-{day}-haiku" for day in (27, 28, 29)]


def test_an_arm_whose_window_was_answered_by_two_models_is_withheld_never_pooled() -> None:
    """The answering model moved inside the window, which no boundary marks: its results are two cells, never one."""
    slots = [_Slot(passed=10, served="model-march"), _Slot(passed=10, served="model-march")]
    slots.append(_Slot(passed=0, served="model-june"))
    host, outcomes = _settled(
        slots, bars=ScheduleBars(fail_on=["missed"], behavior=_BEHAVIOR, window=3), profile=_profile(_ACCURACY)
    )

    (verdict,) = outcomes[0].bars
    assert verdict.decision is None and "its arm's window is split on served model" in verdict.reason
    assert verdict.state == StateOf(state="withheld", reason="split", coordinate="served_model")
    with pytest.raises(ValidationFailedError, match="latest window is split on served model"):
        bars_propose(host.eval_host, None, _SCOPE, schedule="nightly")


def test_one_answering_model_over_the_window_is_read_as_one_arm() -> None:
    slots = [_Slot(passed=4, served="model-march")] * 3
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert (verdict.decision, verdict.state) == ("missed", None)


def test_a_judged_bar_on_uncalibrated_judges_is_handed_on_set_aside_whatever_fail_on_names() -> None:
    _, outcomes = _settled(
        [_Slot(passed=10)] * 3,
        bars=ScheduleBars(fail_on=["missed"], behavior=_BEHAVIOR, window=3),
        profile=_profile(_ACCURACY, _TONE_BAR),
    )

    (outcome,) = outcomes
    (verdict,) = outcome.bars
    assert verdict.measure == _TONE and verdict.decision is None
    assert verdict.state == StateOf(state="set_aside", reason="instrument_unchecked")
    assert "not calibrated" in verdict.reason and "judge_profiles_list" in verdict.reason


def test_a_slot_whose_bars_all_cleared_hands_on_nothing() -> None:
    _, outcomes = _settled([_Slot(passed=10)] * 3, bars=_GATED, profile=_profile(_ACCURACY, _STRIPPED))

    assert outcomes == []


def test_an_undecided_bar_is_handed_on_only_where_fail_on_names_it() -> None:
    """Seven of ten straddles 0.7 over thirty results."""
    slots = [_Slot(passed=7)] * 3
    _, named = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY))
    _, unnamed = _settled(
        slots, bars=ScheduleBars(fail_on=["missed"], behavior=_BEHAVIOR, window=3), profile=_profile(_ACCURACY)
    )

    assert [verdict.decision for verdict in named[0].bars] == ["undecided"]
    assert unnamed == []


def test_a_behaviour_whose_bars_were_dropped_after_the_schedule_was_written_says_so_on_every_run() -> None:
    _, outcomes = _settled(
        [_Slot(passed=10)] * 3, bars=_GATED, profile=_profile(replace(_ACCURACY, behavior="summarise"))
    )

    (outcome,) = outcomes
    assert outcome.outcome == "bars" and outcome.bars == []
    assert f"registers no bar for behaviour {_BEHAVIOR!r}" in outcome.reason


def test_a_bar_on_a_measure_the_schedule_s_runs_never_record_reads_no_data_with_why() -> None:
    """The host declares manual review and registers a bar on it, but this schedule's runs never record it: the bar
    reads no_data, not available, saying no verdict can be read on it, beside the bar its runs do carry."""
    review = Bar(
        behavior=_BEHAVIOR,
        measure="manual_review_rate",
        threshold=0.2,
        higher_is_better=False,
        rationale="past this the review queue backs up",
    )
    _, outcomes = _settled([_Slot(passed=10)] * 3, bars=_GATED, profile=_profile(_ACCURACY, review))

    (outcome,) = outcomes
    (verdict,) = outcome.bars
    assert (verdict.measure, verdict.decision) == ("manual_review_rate", "no_data")
    assert verdict.state == StateOf(state="not_available", reason="not_recorded")
    assert "no verdict can be read on it" in verdict.reason


def test_a_bar_nothing_in_the_window_carries_is_handed_on_whatever_fail_on_names() -> None:
    """A bar nothing in the window carries reads no_data, not available: a gate maps no_data under undecided-bar, but
    a reading that is not counted is said on every run, so a host failing on missed alone still hears it."""
    review = Bar(
        behavior=_BEHAVIOR,
        measure="manual_review_rate",
        threshold=0.2,
        higher_is_better=False,
        rationale="past this the review queue backs up",
    )
    slots = [_Slot(passed=10)] * 3
    _, named = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY, review))
    _, unnamed = _settled(
        slots, bars=ScheduleBars(fail_on=["missed"], behavior=_BEHAVIOR, window=3), profile=_profile(_ACCURACY, review)
    )

    assert [verdict.decision for verdict in named[0].bars] == ["no_data"]
    assert [(verdict.decision, verdict.state) for verdict in unnamed[0].bars] == [
        ("no_data", StateOf(state="not_available", reason="not_recorded"))
    ]


def test_a_window_that_cannot_be_read_hands_on_that_no_bar_was_read() -> None:
    _, outcomes = _settled([_Slot(passed=10)] * 3, bars=_GATED, profile=_profile(_ACCURACY), store=_ResultReadsFail())

    (outcome,) = outcomes
    assert outcome.outcome == "bars" and outcome.bars == []
    assert "no bar was read on this run: reading its window failed (StorageError" in outcome.reason


@pytest.mark.parametrize(("layout", "outcome"), [((4, 5), "cleared"), ((1, 2), "missed")])
def test_a_judged_bar_on_a_judge_its_stored_profile_calibrates_is_decided_by_the_bar_s_rule(
    layout: tuple[int, int], outcome: str
) -> None:
    """The window's own evidence decides no tier for the judge; its stored profile does, as a campaign reads it."""
    slots = [_Slot(passed=10, layout=layout)] * 3
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_LAYOUT_BAR), profiled_judge=True)
    _, read_without = _settled(slots, bars=_GATED, profile=_profile(_LAYOUT_BAR))

    if outcome == "cleared":
        assert outcomes == []
    else:
        (verdict,) = outcomes[0].bars
        assert (verdict.measure, verdict.decision, verdict.value) == (TOYHOST_JUDGED_DIMENSION, "missed", 1.5)
    (unprofiled,) = read_without[0].bars
    assert unprofiled.state == StateOf(state="set_aside", reason="instrument_unchecked"), (
        "without the profile the same judge is not calibrated"
    )


def test_the_window_is_found_past_the_latest_two_hundred_slots_when_they_hold_too_few_completed_runs() -> None:
    """The oldest completed run lies behind two hundred missed days: the window still pools it."""
    slots = [_Slot(passed=0), *[_Slot(passed=0, missed=True)] * 200, _Slot(passed=10), _Slot(passed=10)]
    _, outcomes = _settled(slots, bars=_GATED, profile=_profile(_ACCURACY))

    (verdict,) = outcomes[0].bars
    assert (verdict.window_runs, verdict.decision) == (3, "undecided")
    assert verdict.value == pytest.approx(20 / 30)
    first_day = (_LAST_DAY - timedelta(days=len(slots) - 1)).date().isoformat()
    assert verdict.window_run_ids[0] == f"run-{first_day}-sonnet"


# --- seeding from the window -------------------------------------------------------------------------------------


def test_a_bar_proposed_from_a_schedule_s_window_is_seeded_on_the_reading_it_will_be_read_by() -> None:
    host, _ = _settled([_Slot(passed=8)] * 3, bars=_GATED, profile=_profile(_ACCURACY))

    proposals = bars_propose(host.eval_host, None, _SCOPE, schedule="nightly")

    assert (proposals.campaign_id, proposals.schedule, proposals.behavior) == (None, "nightly", _BEHAVIOR)
    assert proposals.window_run_ids == [f"run-2026-11-{day}-sonnet" for day in (27, 28, 29)]
    assert proposals.window_size == 3
    accuracy = next(bar for bar in proposals.proposals if bar.measure == "field_accuracy")
    interval = wilson_interval(24, 30)
    assert interval is not None
    assert accuracy.threshold == pytest.approx(bar_seed(0.8, interval, higher_is_better=True))
    assert "schedule nightly's window of 3 of 3 completed runs" in accuracy.rationale
    assert "over 30 observations of 10 frozen cases, each read as its own case" in accuracy.rationale
    assert "moved √2 − 1 of the way to the low end of its 95% interval" in accuracy.rationale


def test_a_bar_is_not_proposed_from_a_short_window_or_one_of_two_arms() -> None:
    short, _ = _settled([_Slot(passed=8)] * 2, bars=_GATED, profile=_profile(_ACCURACY))
    two_arms, _ = _settled([_Slot(passed=8, other_arm_passed=5)] * 3, bars=_GATED, profile=_profile(_ACCURACY))

    with pytest.raises(ValidationFailedError, match="holds 2 of 3 completed runs since daily:2026-11-28"):
        bars_propose(short.eval_host, None, _SCOPE, schedule="nightly")
    with pytest.raises(ValidationFailedError, match="window holds 2 arms"):
        bars_propose(two_arms.eval_host, None, _SCOPE, schedule="nightly")


def test_the_bars_propose_action_takes_a_schedule_and_refuses_neither_or_both() -> None:
    host, _ = _settled([_Slot(passed=8)] * 3, bars=_GATED, profile=_profile(_ACCURACY))
    tool = eval_catalogue().mount_all(standard_tools())[0]
    caller = replace(CALLER, scope_id=_SCOPE)

    def call(arguments: dict[str, Any]) -> Any:
        return asyncio.run(tool.call({"action": "bars_propose", **arguments}, host=host, caller=caller))

    served = call({"schedule": "nightly"})
    assert not served.is_error, served.text
    assert BarProposals.model_validate(served.structured).schedule == "nightly"
    assert "from schedule nightly's window of 3 of 3 completed runs" in served.text
    assert "name exactly one of campaign_id and schedule" in call({}).text
    assert "name exactly one of campaign_id and schedule" in call({"schedule": "nightly", "campaign_id": "c"}).text


# --- the reading's power, by seeded simulation -----------------------------------------------------------------

#: Ten frozen cases whose rates spread from 0.55 to 1, at a mean of 0.8.
_CASE_RATES = (0.55, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.9, 0.95, 1.0)

#: The drop a scheduled bar is sized to catch.
_DROP = 0.15


def _window_draw(rng: random.Random, rates: Sequence[float], runs: int, k: int) -> list[bool]:
    return [rng.random() < rate for _ in range(runs) for rate in rates for _ in range(k)]


def _frozen_interval(outcomes: Sequence[bool]) -> tuple[float, tuple[float, float]]:
    """The window's mean and interval as the frozen-case reading states them: each result its own case."""
    interval = proportion_interval(outcomes, list(range(len(outcomes))))
    assert interval is not None
    return sum(outcomes) / len(outcomes), interval


def _window_results(outcomes: Sequence[bool], runs: int, k: int) -> tuple[list[EvalRun], list[EvalResult]]:
    per_run = len(_CASE_RATES) * k
    built_runs = [make_eval_run(id=f"r{run}", scope_id=_SCOPE, status="completed") for run in range(runs)]
    results = [
        make_eval_result(
            id=f"r{index // per_run}-{index}",
            eval_run_id=f"r{index // per_run}",
            scope_id=_SCOPE,
            test_case_id=f"c{index % len(_CASE_RATES)}",
            k_iteration=(index % per_run) // len(_CASE_RATES) + 1,
            host_measures={"field_accuracy": 1.0 if outcome else 0.0},
            rubric_scores=[],
        )
        for index, outcome in enumerate(outcomes)
    ]
    return built_runs, results


@pytest.mark.parametrize(("k", "runs"), [(1, 14), (3, 5)])
def test_a_window_seeded_bar_catches_a_fifteen_point_drop_at_the_default_window_and_rarely_a_steady_one(
    k: int, runs: int
) -> None:
    """At p0 = 0.8 on ten frozen cases with spread rates: a bar seeded from one default window, read on the next.

    The draws run through the reading's own arithmetic, the certified interval with each result its own case, and
    the bar's seed and three-valued rule; the first draws also run through the engine's reading of the same results,
    which must state the same interval.
    """
    assert ScheduleBars().window_for(k) == runs
    rng = random.Random(20261202 + k)
    sims = 2000
    caught = alarmed = straddled = 0
    profile = _profile(replace(_ACCURACY, threshold=0.5))
    for sim in range(sims):
        seed_outcomes = _window_draw(rng, _CASE_RATES, runs, k)
        mean, interval = _frozen_interval(seed_outcomes)
        seed = bar_seed(mean, interval, higher_is_better=True)
        dropped = _frozen_interval(_window_draw(rng, [rate - _DROP for rate in _CASE_RATES], runs, k))[1]
        steady = _frozen_interval(_window_draw(rng, _CASE_RATES, runs, k))[1]
        caught += interval_clears(dropped, seed, margin=None, higher_is_better=True) is False
        steady_verdict = interval_clears(steady, seed, margin=None, higher_is_better=True)
        alarmed += steady_verdict is False
        straddled += steady_verdict is None
        if sim < 3:
            built_runs, results = _window_results(seed_outcomes, runs, k)
            reading = frozen_case_reading(built_runs, results, profile=profile)
            (adjudication,) = reading.adjudications(_BEHAVIOR, tiers=[], profile=profile)
            (verdict,) = adjudication.verdicts
            assert (verdict.value, verdict.ci_low, verdict.ci_high) == pytest.approx((mean, *interval))
    power, false_alarms, undecided = caught / sims, alarmed / sims, straddled / sims
    assert power >= 0.75, f"caught a 15-point drop {power:.1%} of the time at k={k} over {runs} runs"
    assert false_alarms <= 0.05, f"failed a steady behaviour {false_alarms:.1%} of the time at k={k} over {runs} runs"
    # The seed sits about two fifths of the window's half-width under its mean, so a steady window mostly straddles
    # it: `undecided` is "not shown cleared", never a gate (measured 0.80 at both depths).
    assert 0.70 <= undecided <= 0.90, f"a steady behaviour read undecided {undecided:.1%} of the time at k={k}"


def _campaign_case_rates(rng: random.Random, *, icc: float) -> list[float]:
    """Ten case rates around 0.8 whose likeness is ``icc``: drawn from a beta of that intraclass correlation."""
    alpha, beta = 0.8 * (1 / icc - 1), 0.2 * (1 / icc - 1)
    return [rng.betavariate(alpha, beta) for _ in range(len(_CASE_RATES))]


@pytest.mark.parametrize(("k", "runs"), [(1, 14), (3, 5)])
def test_a_campaign_seeded_bar_catches_the_same_drop_far_less_often(k: int, runs: int) -> None:
    """A bar seeded from one ten-case campaign at depth ``k`` (its case-clustered interval), read on the next default
    window, catches a 15-point drop 7% to 40% of the time by how alike the cases are: never near a window-seeded
    bar's 80%."""
    rng = random.Random(20261203 + k)
    sims = 2000
    powers = []
    for icc in (0.05, 0.5, 0.8):
        caught = 0
        for _ in range(sims):
            rates = _campaign_case_rates(rng, icc=icc)
            campaign = [rng.random() < rate for rate in rates for _ in range(k)]
            cases = [case for case in range(len(rates)) for _ in range(k)]
            interval = proportion_interval(campaign, cases)
            assert interval is not None
            seed = bar_seed(sum(campaign) / len(campaign), interval, higher_is_better=True)
            dropped = _frozen_interval(_window_draw(rng, [max(0.0, rate - _DROP) for rate in rates], runs, k))[1]
            caught += interval_clears(dropped, seed, margin=None, higher_is_better=True) is False
        powers.append(caught / sims)
    assert 0.30 <= max(powers) <= 0.45, f"a campaign-seeded bar caught the drop {powers} of the time at k={k}"
    assert 0.03 <= min(powers) <= 0.20, f"alike cases caught the drop {powers} of the time at k={k}"
