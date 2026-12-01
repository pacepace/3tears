"""Recording a cell a host witnessed: the runner's own assembly, its refusals, and what the host writes around it.

:func:`~threetears.evals.run.record_witnessed_cell` builds a cell's result and trace from a
:class:`~threetears.evals.kernel.CandidateOutput` the host observed, through the same function the
runner assembles every completed cell with. The first test is the one that holds that: the toy host's
real run, every cell's output captured as the runner received it, re-recorded through the public
operation under the runner's own ids — and the two records are equal, field for field.

Then each refusal fires (the run's provenance, a judge model, the case's placement, the repeat, a
simulator's stop cause, the kind's declaration), and the shapes a witnessed session needs that a
commissioned one never did: a case under no template, a conversation its participants ended, and the
run's completeness, which the host stamps itself.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from threetears.evals.kernel import (
    CandidateKindDefect,
    CandidateOutput,
    CandidateTelemetry,
    CellSummary,
    StorageError,
    summarize_completeness,
)
from threetears.evals.schema import (
    ConversationStopCause,
    EvalResult,
    EvalRun,
    EvalTestCase,
    JudgedArtifact,
    JudgeEvidence,
    RoleUsage,
)
from threetears.evals.schema.world_events import WorldEvent
from threetears.evals.schema import CellTrace
from threetears.evals.kernel.host import EvalHost
from threetears.evals.schema.models import eval_trace_doc_id
from threetears.evals.run import RunnerOptions, execute_run, record_witnessed_cell, sweep_abandoned_runs
from threetears.evals.run.runner import RunCallbacks
from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND, ScriptedExtractionClient, ToyExtractorKind
from packages.evals.tests.fixtures.toyhost.run import (
    RUN_MODELS,
    toyhost_arming_template,
    toyhost_run,
    toyhost_test_cases,
)
from packages.evals.tests.off_loop import off_loop

#: The instant every hand-recorded cell here is stamped with.
_AT = "2026-10-05T12:00:00+00:00"


class _RecordingKind:
    """The toy extractor, wrapped so each output it hands the runner is kept for the cell it ended.

    Delegates every call; the only addition is :attr:`last`, read by the run's ``on_result`` callback,
    which fires once per cell after that cell's ``invoke`` — so the pairing is exact.
    """

    def __init__(self, inner: ToyExtractorKind) -> None:
        self.inner = inner
        self.judged_artifact = inner.judged_artifact
        self.max_concurrent_cells = inner.max_concurrent_cells
        self.last: CandidateOutput | None = None

    async def prepare(self, **kwargs: Any) -> Any:
        return await self.inner.prepare(**kwargs)

    async def invoke(self, instance: Any, test_case: EvalTestCase, sink: Any) -> CandidateOutput:
        self.last = await self.inner.invoke(instance, test_case, sink)
        return self.last


async def _runner_cells() -> tuple[EvalHost, EvalRun, list[EvalTestCase], list[tuple[EvalResult, CandidateOutput]]]:
    """Run the toy host's arming template on one model through the real runner, keeping each cell's output.

    :return: The host, the run, its cases, and each stored result beside the output its kind returned.
    :rtype: tuple[EvalHost, EvalRun, list[EvalTestCase], list[tuple[EvalResult, CandidateOutput]]]
    """
    host = toyhost_host()
    world = host.profile.world
    assert world is not None
    template = toyhost_arming_template()
    inner = ToyExtractorKind(
        client=ScriptedExtractionClient(), world=world, judged=False, goal_checks=tuple(template.goal_state_checks)
    )
    kind = _RecordingKind(inner)
    cases = toyhost_test_cases(template)
    run = toyhost_run(model=RUN_MODELS[0], template=template, kind=inner, world=world)
    off_loop(host.storage.save_eval_run, run)
    paired: list[tuple[EvalResult, CandidateOutput]] = []

    async def on_result(result: EvalResult) -> None:
        assert kind.last is not None
        paired.append((result, kind.last))

    started = datetime.now(UTC)
    await execute_run(
        host,
        run=run,
        template=template,
        test_cases=cases,
        judge_service=None,
        options=RunnerOptions(candidate_kinds={TOY_EXTRACTOR_KIND: lambda _cell: kind}),
        callbacks=RunCallbacks(on_result=on_result),
    )
    # The runner still gives each cell its own id (derived from the cell) and stamp, passed into the assembly.
    finished = datetime.now(UTC)
    assert all(started <= datetime.fromisoformat(result.scored_at) <= finished for result, _ in paired)
    assert len({result.id for result, _ in paired}) == len(paired)
    # The run names the cases it ran — the denominator the witnessed op holds a case to.
    assert run.test_case_ids == [case.id for case in cases]
    return host, run, cases, paired


async def test_a_witnessed_cell_is_the_runners_cell_for_the_same_output() -> None:
    """One assembly path: every cell the runner recorded, re-recorded from its output, is the same record."""
    host, run, cases, paired = await _runner_cells()
    assert run.apparatus_provenance == "witnessed"
    by_id = {case.id: case for case in cases}
    assert len(paired) == len(cases) * run.k_runs
    # The arming template fires a trigger, so the world-event and end-state hops are exercised, not empty.
    assert all(result.world_events for result, _ in paired)
    # The toy run names its template; a witnessed run names one only to be judged against it, and its cases never.
    unjudged = run.model_copy(update={"template_id": None})
    for runner_result, output in paired:
        # The runner's cell fired its hold through the rig, which a witnessed session cannot hold — no rig and no
        # seed (refused below). The host records the same firing as the world's own, unarmed, and the assembly
        # carries what it is handed through verbatim, so the records still agree on every other field.
        fired = runner_result.world_events
        assert fired is not None, runner_result.id
        observed = [event.model_copy(update={"caused_by": "world", "armed": False}) for event in fired]
        assert observed and all(event.caused_by == "rig" for event in fired)
        runner_trace = off_loop(host.storage.load_eval_trace, runner_result.id, runner_result.scope_id)
        assert runner_trace is not None
        result, trace = await record_witnessed_cell(
            host,
            unjudged,
            by_id[runner_result.test_case_id].model_copy(update={"template_id": None}),
            output,
            k_iteration=runner_result.k_iteration,
            result_id=runner_result.id,
            scored_at=runner_result.scored_at,
            judged_artifact=JudgedArtifact.UNJUDGED,
            world_events=observed,
            end_state=runner_trace.end_state,
        )
        assert result.world_events == observed
        # ``has_trace`` is the store's fact about the write, set when the runner's pair was saved.
        assert result.model_dump(exclude={"has_trace", "world_events"}) == runner_result.model_dump(
            exclude={"has_trace", "world_events"}
        )
        assert trace.model_dump() == runner_trace.model_dump()


def _witnessed_run(**overrides: Any) -> tuple[EvalHost, EvalRun, EvalTestCase]:
    """A witnessed run under no template, with one template-less case, as a capturing host writes them."""
    host = toyhost_host()
    case = EvalTestCase(
        id="session-1", scope_id="toy", template_id=None, variation_params={"table": "tuesday"}, host_payload={}
    )
    fields: dict[str, Any] = {
        "id": "run-witnessed",
        "scope_id": "toy",
        "template_id": None,
        "candidate_model": "gm/model",
        "candidate_kind": TOY_EXTRACTOR_KIND,
        "test_case_ids": [case.id],
        "apparatus_provenance": "witnessed",
    }
    fields.update(overrides)
    return host, make_eval_run(**fields), case


def _output(**overrides: Any) -> CandidateOutput:
    fields: dict[str, Any] = {
        "output": [{"role": "player", "content": "we open the door"}, {"role": "gm", "content": "it creaks"}],
        "telemetry": CandidateTelemetry(
            usage=[RoleUsage(role="candidate", model="gm/model", call_count=2, cost_usd=0.5, price_source="script")]
        ),
        "stop_cause": ConversationStopCause.PARTICIPANTS_ENDED,
    }
    fields.update(overrides)
    return CandidateOutput(**fields)


async def _record(host: EvalHost, run: EvalRun, case: EvalTestCase, output: CandidateOutput, **overrides: Any) -> Any:
    call: dict[str, Any] = {
        "k_iteration": 1,
        "result_id": "result-1",
        "scored_at": _AT,
        "judged_artifact": JudgedArtifact.UNJUDGED,
    }
    call.update(overrides)
    return await record_witnessed_cell(host, run, case, output, **call)


async def test_a_session_its_participants_ended_is_recorded_under_no_template_with_the_callers_ids() -> None:
    host, run, case = _witnessed_run()
    result, trace = await _record(host, run, case, _output())
    assert (result.id, result.scored_at, trace.id) == ("result-1", _AT, eval_trace_doc_id("result-1"))
    assert result.stop_cause is ConversationStopCause.PARTICIPANTS_ENDED
    assert (result.test_case_id, result.candidate_kind, result.model) == ("session-1", TOY_EXTRACTOR_KIND, "gm/model")
    assert result.judge_model is None and result.termination == "completed"
    assert result.cost_usd == 0.5
    # Persisted by the host, not by the op: the case and the pair round-trip through the engine's store.
    off_loop(host.storage.save_test_case, case)
    off_loop(host.storage.save_eval_result, result, trace)
    assert off_loop(host.storage.load_test_case, "session-1", "toy") == case
    stored = off_loop(host.storage.load_eval_result, "result-1", "toy")
    assert stored is not None and stored.stop_cause is ConversationStopCause.PARTICIPANTS_ENDED


async def test_recording_the_same_observation_twice_is_the_same_record() -> None:
    host, run, case = _witnessed_run()
    first = await _record(host, run, case, _output())
    second = await _record(host, run, case, _output())
    assert [doc.model_dump() for doc in first] == [doc.model_dump() for doc in second]


async def test_spans_the_host_collected_land_on_the_trace_and_the_latency() -> None:
    host, run, case = _witnessed_run()
    spans = CellTrace(spans=[{"name": "agent.invoke"}], total_ms=1200.0, llm_ms=900.0, tool_ms=None)
    result, trace = await _record(host, run, case, _output(), spans=spans)
    assert trace.otel_trace == [{"name": "agent.invoke"}]
    assert result.latency is not None
    assert (result.latency.total_ms, result.latency.llm_ms, result.latency.tool_ms) == (1200.0, 900.0, None)


async def test_a_witnessed_runs_completeness_is_summarized_from_the_cells_its_host_recorded() -> None:
    host, run, case = _witnessed_run(k_runs=2)
    cells = [
        CellSummary.from_result(
            (await _record(host, run, case, _output(), k_iteration=k, result_id=f"r-{k}"))[0], persisted=p
        )
        for k, p in ((1, True), (2, False))
    ]
    completeness = summarize_completeness(run, cells)
    assert (completeness.expected_cells, completeness.produced_cells, completeness.persisted_cells) == (2, 2, 1)
    assert completeness.degraded


async def test_a_host_closes_its_witnessed_run_through_public_doors_and_no_sweep_writes_it_lost() -> None:
    """The terminal state the recording asks of the host, written with public names alone: the run completed with its
    completeness summarized from the cells it recorded and saved. A sweep for runs left by a gone process then leaves
    it as written, where a run the host never closed is written lost."""
    host, run, case = _witnessed_run(k_runs=2, status="running")
    _, open_run, _ = _witnessed_run(id="run-left-open", status="running")
    off_loop(host.storage.save_test_case, case)
    for held in (run, open_run):
        off_loop(host.storage.save_eval_run, held)
    cells = []
    for k in (1, 2):
        result, trace = await _record(host, run, case, _output(), k_iteration=k, result_id=f"r-{k}")
        try:
            off_loop(host.storage.save_eval_result, result, trace)
            persisted = True
        except StorageError:
            persisted = False
        cells.append(CellSummary.from_result(result, persisted=persisted))

    closed = run.model_copy(
        update={"status": "completed", "completed_at": _AT, "completeness": summarize_completeness(run, cells)}
    )
    off_loop(host.storage.save_eval_run, closed)
    swept = off_loop(sweep_abandoned_runs, host.storage, ["toy"])

    assert swept.cancelled_run_ids == ["run-left-open"], "only the run its host never closed is written lost"
    stored = off_loop(host.storage.load_eval_run, run.id, "toy")
    assert stored is not None and (stored.status, stored.lost) == ("completed", None)
    assert stored.completeness is not None
    assert (stored.completeness.expected_cells, stored.completeness.persisted_cells) == (2, 2)
    assert not stored.completeness.degraded


@pytest.mark.parametrize(
    ("run_overrides", "case_overrides", "call_overrides", "names"),
    [
        pytest.param(
            {"apparatus_provenance": "commissioned"}, {}, {}, "only a witnessed run's cells", id="commissioned-run"
        ),
        pytest.param(
            {"judge_model": "judge/model"}, {}, {}, "names a template exactly when it is judged", id="judge-no-template"
        ),
        pytest.param(
            {"template_id": "tpl-1"}, {}, {}, "names a template exactly when it is judged", id="template-no-judge"
        ),
        pytest.param({"test_case_ids": ["session-2"]}, {}, {}, "is not one of run", id="case-outside-the-run"),
        pytest.param({}, {"scope_id": "elsewhere"}, {}, "a witnessed cell's case belongs", id="case-in-another-scope"),
        pytest.param({}, {"template_id": "tpl-1"}, {}, "a witnessed case names none", id="case-under-a-template"),
        pytest.param({}, {}, {"k_iteration": 2}, r"outside run run-witnessed's repeats \(1\.\.1\)", id="k-past-k-runs"),
        pytest.param({}, {}, {"k_iteration": 0}, r"outside run run-witnessed's repeats", id="k-zero"),
    ],
)
async def test_a_cell_that_does_not_belong_to_a_witnessed_run_is_refused(
    run_overrides: dict[str, Any], case_overrides: dict[str, Any], call_overrides: dict[str, Any], names: str
) -> None:
    host, run, case = _witnessed_run(**run_overrides)
    case = case.model_copy(update=case_overrides)
    with pytest.raises(ValueError, match=names):
        await _record(host, run, case, _output(), **call_overrides)


@pytest.mark.parametrize(
    "cause",
    [ConversationStopCause.USER_DONE, ConversationStopCause.SIMULATOR_ERROR, ConversationStopCause.BUDGET_STOPPED],
)
async def test_an_engine_driven_stop_cause_is_refused_on_an_observed_session(cause: ConversationStopCause) -> None:
    """The simulator's two causes and the run's cost cap cutting a conversation short all need a conversation the engine drove."""
    host, run, case = _witnessed_run()
    with pytest.raises(ValueError, match=f"cannot have stopped on '{cause.value}'"):
        await _record(host, run, case, _output(stop_cause=cause))


@pytest.mark.parametrize("cause", [None, ConversationStopCause.MAX_TURNS, ConversationStopCause.APPARATUS_ERROR])
async def test_every_other_stop_cause_is_recorded(cause: ConversationStopCause | None) -> None:
    host, run, case = _witnessed_run()
    assert (await _record(host, run, case, _output(stop_cause=cause)))[0].stop_cause == cause


#: A firing the world made on its own account, as a witnessed session records one: the world's, and unarmed.
_WORLD_FIRING = WorldEvent(
    kind="event", dimension="payment_hold", condition="a hold lands", caused_by="world", event="audit"
)


@pytest.mark.parametrize(
    ("event", "claims"),
    [
        pytest.param(
            _WORLD_FIRING.model_copy(update={"armed": True}), r"claims armed=True:", id="world-caused-but-armed"
        ),
        pytest.param(
            _WORLD_FIRING.model_copy(update={"caused_by": "rig", "armed": True}),
            r'claims armed=True and caused_by="rig":',
            id="rig-fired",
        ),
        pytest.param(WorldEvent(kind="ambient", caused_by="rig", turn=1), r'claims caused_by="rig":', id="ambient"),
    ],
)
async def test_a_world_event_only_a_rig_could_produce_is_refused(event: WorldEvent, claims: str) -> None:
    """No seed armed a witnessed session and no rig moved it: an armed or rig-caused event is a rig's record."""
    host, run, case = _witnessed_run()
    with pytest.raises(ValueError, match=claims):
        await _record(host, run, case, _output(), world_events=[_WORLD_FIRING, event])


async def test_the_world_s_own_unarmed_firings_are_recorded() -> None:
    """The control for the refusal above: the same firing, the world's and unarmed, is what a witnessed cell holds."""
    host, run, case = _witnessed_run()
    result, _trace = await _record(host, run, case, _output(), world_events=[_WORLD_FIRING])
    assert result.world_events == [_WORLD_FIRING]


async def test_output_contradicting_the_kinds_declaration_is_refused() -> None:
    host, run, case = _witnessed_run()
    with pytest.raises(CandidateKindDefect):
        await _record(host, run, case, _output(), judged_artifact=JudgedArtifact.TRANSCRIPT)
    evidence = JudgeEvidence(case_material="the dungeon", artifact="we open the door")
    with pytest.raises(CandidateKindDefect):
        await _record(host, run, case, _output(judge_evidence=evidence))
    # The declaration honoured: evidence rendered for a transcript kind is kept with its declaration.
    _, trace = await _record(
        host, run, case, _output(judge_evidence=evidence), judged_artifact=JudgedArtifact.TRANSCRIPT
    )
    assert (trace.judge_evidence, trace.judged_artifact) == (evidence, JudgedArtifact.TRANSCRIPT)


async def test_background_spend_reported_twice_is_refused() -> None:
    host, run, case = _witnessed_run()
    usage = [RoleUsage(role="inner_agent", model="scout/model", call_count=1, cost_usd=0.1, price_source="script")]
    with pytest.raises(ValueError, match="reported inner_agent usage on its telemetry"):
        await _record(host, run, case, _output(telemetry=CandidateTelemetry(usage=usage)))


async def test_a_kind_landing_the_derived_accuracy_is_refused() -> None:
    host, run, case = _witnessed_run()
    with pytest.raises(ValueError, match="which the engine derives from each observation's 'match'"):
        await _record(host, run, case, _output(host_measures={"match": True, "accuracy": 1.0}))
    # The verdict alone is the shape a classifier lands.
    assert (await _record(host, run, case, _output(host_measures={"match": True})))[0].host_measures == {"match": True}


async def test_a_host_measure_its_declared_type_does_not_fit_is_refused_and_never_coerced() -> None:
    host, run, case = _witnessed_run()
    with pytest.raises(ValueError, match=r"landed 'match' \(declared boolean, recorded as a number\) on host_measures"):
        await _record(host, run, case, _output(host_measures={"match": 1.0}))
    assert (await _record(host, run, case, _output(host_measures={"match": False})))[0].host_measures == {
        "match": False
    }


# --- a case under no template --------------------------------------------------------------------


def test_a_case_must_state_its_template_even_when_it_has_none() -> None:
    with pytest.raises(ValidationError, match="template_id"):
        EvalTestCase(id="c", scope_id="toy")  # type: ignore[call-arg]
    assert EvalTestCase(id="c", scope_id="toy", template_id=None).template_id is None
