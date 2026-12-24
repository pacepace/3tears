"""What one cell's failure costs, and what its spend is recorded as — driven through the real runner.

Every case here is producer-built: the toy host's kind and the engine's own :func:`execute_run`
produce the result, and the assertion reads what storage holds. The defects these pin were each a
record the runner WROTE wrongly, so a hand-built result could not have shown any of them.

* A judge reply whose ``reasoning`` is not a string is a judge-reply defect for that dim, with its
  spend kept — never a run failure.
* An apparatus fault — any :class:`ApparatusError` but a :class:`ReplayMiss` — out of a kind's ``prepare`` or
  ``invoke`` excludes THAT cell with what it had spent, and the run goes on; a run whose every cell
  the rig excluded measured nothing and fails. A recording that cannot serve the run (a ``ReplayMiss``, a host's own
  among them, and a refusal while recording) records its cell the same way and fails the run.
* A deadline in the judge phase keeps the cell's evidence and the scores that came back, names each
  dim that did not finish, and leaves the cell one a re-judge can recover.
* A cancel that lands mid-cell records the cell's spend before the cancel ends the run.
* Unpriced spend is unknown, never zero: a cell with an unpriced model call costs ``None``, a capped
  run stops on it, and every aggregate leaves it out of its dollars and counts it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.schema import CallLedger, CompletionProtocolDefect, EvalResult
from threetears.evals.kernel import EvalStorage, WorldSession
from threetears.evals.kernel.candidate_kind import (
    CandidateKindDefect,
    CandidateOutput,
    CandidateTelemetry,
    CellSink,
    CellSpanWindow,
    VariantConfig,
)
from threetears.evals.kernel.host import ApparatusError, EvalHost, ReplayMiss, WorldRegistry
from threetears.evals.schema import SubjectSnapshot
from threetears.evals.schema.models import (
    DEFAULT_JUDGE_TEMPERATURE,
    CassetteKey,
    EvalTemplate,
    EvalTestCase,
    EvalTrace,
    JudgedArtifact,
    RoleUsage,
    RubricDim,
    WorldSeed,
)
from threetears.evals.kernel.result_condition import ResultOutcome, classify_result
from threetears.evals.kernel.cassettes import CassetteMiss, CellCassettes
from threetears.evals.run.judge import CANNOT_TELL, JUDGE_REQUEST_SETTINGS
from threetears.evals.run.launch import build_judge_service
from threetears.evals.run.lifecycle import rejudge_result
from threetears.evals.analysis.bundle.assemble import assemble_context_bundle
from threetears.evals.analysis.lenses.cost_estimate import compute_estimate_cost
from threetears.evals.analysis.lenses.program_budget import compute_program_budget
from threetears.evals.analysis.lenses.orphaned_runs import compute_orphaned_runs
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.run.budget import BudgetStoppedError, EvalRunCostCap
from threetears.evals.run.jobs import EvalJobManager
from threetears.evals.run.runner import (
    EveryCellApparatusFailedError,
    NothingMeasuredError,
    RunnerOptions,
    execute_run,
    grade_goal_checks,
)
from packages.evals.tests.bound_client_support import ClientDouble
from packages.evals.tests.job_support import InMemoryRunStore, settled
from packages.evals.tests.factories import make_eval_result, make_eval_run, make_campaign
from packages.evals.tests.scripted_table import ScriptedTable, actor
from threetears.evals.schema.models import ConversationSpec, ConversationStopCause
from threetears.evals.run import drive_conversation
from threetears.evals.run.simulator import CandidateTurn, SimulatorTurn, TurnDriver
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.judge import (
    FAITHFULNESS_DIM,
    TOY_JUDGE_MODEL,
    ToyJudgeCompletion,
    toyhost_judged_template,
)
from packages.evals.tests.fixtures.toyhost.kind import (
    DOCUMENT_PARAM,
    TOY_EXTRACTOR_KIND,
    ScriptedExtractionClient,
    ToyExtractorInstance,
    ToyExtractorKind,
)
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_run, toyhost_template, toyhost_test_cases
from packages.evals.tests.off_loop import off_loop
from threetears.evals.testing import RecordedCompletions, RecordingRefused

# =============================================================================
# The drive: one toy run through the real runner, as small as the case needs
# =============================================================================


@dataclass
class _Drive:
    """One toy run, and what it left in storage."""

    host: EvalHost
    run_id: str
    scope_id: str
    cases: list[EvalTestCase]

    @property
    def storage(self) -> EvalStorage:
        """The host's store."""
        return self.host.storage

    @property
    def results(self) -> list[EvalResult]:
        """Every result the run stored."""
        return off_loop(self.storage.query_eval_results_by_run, self.run_id, self.scope_id)

    def result_for(self, case: EvalTestCase) -> EvalResult:
        """The one result stored for ``case``."""
        (result,) = [result for result in self.results if result.test_case_id == case.id]
        return result

    def trace(self, result: EvalResult) -> EvalTrace | None:
        """The trace stored beside one result."""
        return self.storage.load_eval_trace(result.id, self.scope_id)


KindFor = Callable[[WorldRegistry], ToyExtractorKind]


#: The toy template's goal checks, which every toy extractor below grades.
_TOY_CHECKS = tuple(toyhost_template().goal_state_checks)


def _drive(
    kind_for: KindFor | None = None,
    *,
    judge: Any = None,
    n_cases: int = 1,
    cell_timeout_s: float | None = None,
    template: EvalTemplate | None = None,
    cap: EvalRunCostCap | None = None,
    max_concurrent_cells: int = 1,
) -> tuple[_Drive, Callable[[], Any]]:
    """Set up a toy run over ``n_cases`` invoices at ``k=1``, judged by ``judge`` when one is given.

    Returned unstarted, with the coroutine that runs it, so a test can read the drive after a run
    that raised and can cancel one mid-cell. A judged drive is launch-shaped: the template and cases
    are stored and the run records the judge attribution the launch's own judge build makes, so a
    re-judge of what it stored is the one an operator would make.

    :param kind_for: Builds the kind from the host's world; ``None`` is the shipped toy extractor,
        judged when ``judge`` is.
    :ptype kind_for: KindFor | None
    :param judge: A judge client — the host's judge for this drive and for any re-judge after it — or
        ``None`` for no judging.
    :ptype judge: Any
    :param n_cases: How many of the three invoices to run.
    :ptype n_cases: int
    :param cell_timeout_s: The cell deadline; ``None`` keeps the runner's default.
    :ptype cell_timeout_s: float | None
    :param template: The template; ``None`` is the toy template, with its rubric when judged.
    :ptype template: EvalTemplate | None
    :param cap: The run's cost cap, gating each cell and recording each result's cost as a launch
        wires it; ``None`` for none.
    :ptype cap: EvalRunCostCap | None
    :param max_concurrent_cells: How many cells run at once.
    :ptype max_concurrent_cells: int
    :return: The drive, and the no-argument coroutine function that runs it — and, however it ends,
        marks the run ``completed`` as the job manager would.
    :rtype: tuple[_Drive, Callable[[], Any]]
    """
    host = toyhost_host(clients=(lambda _role, _model, *, temperature=None: judge) if judge is not None else None)
    world = host.profile.world
    assert world is not None
    if template is None:
        template = toyhost_judged_template() if judge is not None else toyhost_template()
    kind = (
        kind_for(world)
        if kind_for is not None
        else ToyExtractorKind(
            client=ScriptedExtractionClient(),
            world=world,
            judged=judge is not None,
            goal_checks=tuple(template.goal_state_checks),
        )
    )
    cases = toyhost_test_cases(template)[:n_cases]
    host.storage.save_template(template)
    for case in cases:
        host.storage.save_test_case(case)
    run_fields: dict[str, Any] = {"k_runs": 1, "test_case_ids": [case.id for case in cases]}
    service = None
    if judge is not None:
        run_judge = build_judge_service(host, template, TOY_JUDGE_MODEL, judged_artifact=JudgedArtifact.DOCUMENT)
        service = run_judge.service
        run_fields |= {
            "judge_model": TOY_JUDGE_MODEL,
            "effective_judges": run_judge.effective_judges,
            "judge_config_ids": {dim: config.id for dim, config in run_judge.configs.items()},
            "judge_asked_settings": JUDGE_REQUEST_SETTINGS,
            "judge_temperature": DEFAULT_JUDGE_TEMPERATURE,
        }
    run = toyhost_run(model=RUN_MODELS[0], template=template, kind=kind, world=world).model_copy(update=run_fields)
    host.storage.save_eval_run(run)
    options = RunnerOptions(
        candidate_kinds={TOY_EXTRACTOR_KIND: lambda _cell: kind}, max_concurrent_cells=max_concurrent_cells
    )
    if cell_timeout_s is not None:
        options.cell_timeout_s = cell_timeout_s

    async def go() -> None:
        try:
            await execute_run(
                host,
                run=run,
                template=template,
                test_cases=cases,
                judge_service=service,
                options=options,
                budget_gate=cap.check if cap is not None else None,
                on_cost=cap.record if cap is not None else None,
            )
        finally:
            off_loop(host.storage.save_eval_run, run.model_copy(update={"status": "completed"}))

    return _Drive(host=host, run_id=run.id, scope_id=run.scope_id, cases=cases), go


async def _driven(kind_for: KindFor | None = None, **kwargs: Any) -> _Drive:
    """:func:`_drive`, run to its end."""
    drive, go = off_loop(_drive, kind_for, **kwargs)
    await go()
    return drive


def _dim_of(system: str) -> str:
    """The dim a judge prompt asks to be scored."""
    match = re.search(r'the single key "(.+?)"', system)
    assert match is not None
    return match.group(1)


@dataclass
class _ScriptedJudge(ClientDouble):
    """A judge client answering each dim with its scripted reply, priced the way a provider prices it.

    A dim named in ``hangs`` never answers — the call waits until the cell's deadline cancels it.
    """

    replies: dict[str, dict[str, Any]] = field(default_factory=dict)
    default: dict[str, Any] | None = None
    hangs: set[str] = field(default_factory=set)
    cost_usd: float | None = 0.0004
    #: The dim of every call, in call order.
    calls: list[str] = field(default_factory=list)
    #: How many of the first calls answer with a completion carrying no ``temperature`` — a host's type that
    #: breaks the protocol. Every call after them waits until something cancels it, when ``then_hang``.
    temperatureless: int = 0
    then_hang: bool = False
    #: The dims whose call raises, as a provider that is down does.
    raises: set[str] = field(default_factory=set)
    #: What it prices each call at before it is made; ``None`` is a judge that cannot say, as one with no
    #: ``price_ceiling`` at all. Under an enforcing cap a priced phase runs its calls side by side, and an unpriced one
    #: one call at a time.
    ceiling_usd: float | None = None

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, str] | None = None) -> float | None:
        """The scripted ceiling, whatever the prompt.

        :return: :attr:`ceiling_usd`.
        :rtype: float | None
        """
        del system, user, response_format
        return self.ceiling_usd

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, str] | None = None
    ) -> ToyJudgeCompletion:
        """Answer the dim the prompt asks for.

        :param system: The system prompt, which names the dim.
        :ptype system: str
        :param user: Ignored.
        :ptype user: str
        :param response_format: Ignored.
        :ptype response_format: dict[str, str] | None
        :return: The dim's reply.
        :rtype: ToyJudgeCompletion
        """
        dim = _dim_of(system)
        self.calls.append(dim)
        if dim in self.raises:
            raise RuntimeError("the judge provider is down")
        if len(self.calls) > self.temperatureless and (dim in self.hangs or (self.temperatureless and self.then_hang)):
            await asyncio.Event().wait()
        reply = self.replies.get(dim, self.default)
        assert reply is not None, f"no reply scripted for {dim}"
        if len(self.calls) <= self.temperatureless:
            return _TemperaturelessCompletion(content=json.dumps(reply))  # type: ignore[return-value]
        return ToyJudgeCompletion(
            content=json.dumps(reply),
            input_tokens=100,
            output_tokens=40,
            cost_usd=self.cost_usd,
            model=TOY_JUDGE_MODEL,
            price_source="toyhost_script" if self.cost_usd is not None else None,
        )

    async def aclose(self) -> None:
        """Nothing to release."""


@dataclass(frozen=True)
class _TemperaturelessCompletion:
    """A host's completion type that left ``temperature`` out of the CompletionResult protocol."""

    content: str
    input_tokens: int | None = 100
    output_tokens: int | None = 40
    cost_usd: float | None = 0.0004
    model: str = TOY_JUDGE_MODEL
    price_source: str | None = "toyhost_script"
    reasoning_tokens: int | None = None
    stop_reason: str = "end_turn"
    served_model: str | None = None


def _scored(dim: str, score: int = 4) -> dict[str, Any]:
    return {"reasoning": f"{dim} read as a {score}", "criteria_scores": {dim: score}}


# =============================================================================
# A malformed judge reply is that dim's defect, with its spend kept
# =============================================================================


async def test_a_cannot_tell_whose_reasoning_is_not_a_string_is_a_judge_defect_not_a_failed_run() -> None:
    judge = _ScriptedJudge(
        default={"reasoning": {"missing": "the totals"}, "criteria_scores": {FAITHFULNESS_DIM: CANNOT_TELL}}
    )

    drive = await _driven(judge=judge)

    (result,) = drive.results
    assert result.judge_error is not None and FAITHFULNESS_DIM in result.judge_error
    assert "Failed to parse" in result.judge_error
    assert result.judge_cannot_tell == {}
    # Both paid attempts are on the record.
    (judge_row,) = [row for row in result.usage if row.role == "judge"]
    assert judge_row.call_count == 2 == len(judge.calls)
    assert judge_row.cost_usd == pytest.approx(0.0008)


# =============================================================================
# An apparatus fault excludes its cell, never the run; a replay miss fails the run
# =============================================================================

#: What the kind below had billed before the rig broke under it.
_SPENT_BEFORE_THE_FAULT = 0.0031


class _RigBreaksUnderKind(ToyExtractorKind):
    """A toy extractor whose tool boundary re-raises a rig fault, as the cassette seam tells it to.

    It breaks on the documents named in ``breaks_on``, after a first call it has already paid for
    and reported through the sink; every other cell runs as the shipped kind does. The fault is a seeded payload that
    no longer rebuilds, which excludes its one cell, or with ``misses`` a replay miss, which fails the run.
    """

    def __init__(self, *args: Any, breaks_on: frozenset[str], misses: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.breaks_on = breaks_on
        self.misses = misses

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        if test_case.variation_params[DOCUMENT_PARAM] not in self.breaks_on:
            return await super().invoke(instance, test_case, sink)
        sink.report_progress(
            lambda: CandidateOutput(
                output=[{"turn": "asked the ledger for the vendor"}],
                telemetry=CandidateTelemetry(
                    usage=[
                        RoleUsage(
                            role="candidate",
                            model=instance.model,
                            prompt_tokens=300,
                            completion_tokens=20,
                            cost_usd=_SPENT_BEFORE_THE_FAULT,
                            price_source="toyhost_script",
                            call_count=1,
                        )
                    ],
                ),
            )
        )
        if not self.misses:
            raise ApparatusError("the ledger's seeded payload no longer rebuilds as the type its seam declares")
        assert test_case.template_id is not None
        raise CassetteMiss(
            CassetteKey(
                corpus_id="capture-run",
                template_id=test_case.template_id,
                test_case_id=test_case.id,
                tool="ledger",
                action="lookup",
                params_hash="0" * 16,
                occurrence=0,
            )
        )


def _breaking_on(*documents: str, misses: bool = False) -> KindFor:
    return lambda world: _RigBreaksUnderKind(
        client=ScriptedExtractionClient(),
        world=world,
        breaks_on=frozenset(documents),
        misses=misses,
        goal_checks=_TOY_CHECKS,
    )


async def test_an_apparatus_fault_mid_cell_excludes_that_cell_with_its_spend_and_the_run_goes_on() -> None:
    first = toyhost_test_cases(toyhost_template())[0]

    drive = await _driven(_breaking_on(first.variation_params[DOCUMENT_PARAM]), n_cases=3)

    assert len(drive.results) == 3, "the fault ended one cell, not the run"
    faulted = drive.result_for(first)
    assert faulted.termination == "apparatus_failed"
    assert faulted.infra_error is not None and faulted.infra_error.startswith("apparatus: ApparatusError: ")
    assert faulted.candidate_error is None
    assert classify_result(faulted) is ResultOutcome.INFRA_EXCLUDE
    (row,) = faulted.usage
    assert row.cost_usd == _SPENT_BEFORE_THE_FAULT
    assert faulted.cost_usd == _SPENT_BEFORE_THE_FAULT
    trace = off_loop(drive.trace, faulted)
    assert trace is not None and trace.trace == [{"turn": "asked the ledger for the vendor"}]
    others = [result for result in drive.results if result.id != faulted.id]
    assert [result.termination for result in others] == ["completed", "completed"]


async def test_a_candidate_s_replay_miss_on_one_cell_fails_the_run_naming_the_call_with_its_spend() -> None:
    """One cell of three asks its cassettes what the corpus never recorded. That cell was once excluded and the run
    completed on the other two, so a replay read on fewer cells in silence. The next cell reads the same corpus, so a
    miss fails the run (owner ruling, #1162): the cell is recorded apparatus_failed naming the call, with what it
    had spent, and the run raises the miss."""
    first = toyhost_test_cases(toyhost_template())[0]
    drive, go = off_loop(_drive, _breaking_on(first.variation_params[DOCUMENT_PARAM], misses=True), n_cases=3)

    with pytest.raises(CassetteMiss, match="the corpus never recorded tool='ledger' action='lookup'"):
        await go()

    faulted = drive.result_for(first)
    assert faulted.termination == "apparatus_failed"
    assert faulted.infra_error is not None and faulted.infra_error.startswith("apparatus: CassetteMiss: ")
    assert "tool='ledger' action='lookup'" in faulted.infra_error
    assert faulted.candidate_error is None
    assert faulted.cost_usd == _SPENT_BEFORE_THE_FAULT
    others = [result for result in drive.results if result.id != faulted.id]
    assert all(result.termination == "completed" for result in others)


class _DeclinedAfterBillingKind(ToyExtractorKind):
    """A toy extractor whose provider declined every call, after a first call it was billed for.

    It reports the decline as the package's kinds do, on ``infra_errors``, so each cell is excluded for a fault the
    harness recorded on it, with its spend.
    """

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        return CandidateOutput(
            infra_errors=[
                "apparatus: the extractor call was declined by the provider: openrouter 503: No allowed providers"
            ],
            telemetry=CandidateTelemetry(
                usage=[
                    RoleUsage(
                        role="candidate",
                        model=instance.model,
                        prompt_tokens=300,
                        completion_tokens=20,
                        cost_usd=_SPENT_BEFORE_THE_FAULT,
                        price_source="toyhost_script",
                        call_count=1,
                    )
                ],
            ),
        )


def _declined_after_billing(world: Any) -> _DeclinedAfterBillingKind:
    return _DeclinedAfterBillingKind(client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS)


async def test_a_run_whose_every_cell_was_declined_ends_measuring_nothing_after_storing_each_cell() -> None:
    drive, go = off_loop(_drive, _declined_after_billing, n_cases=3)
    with pytest.raises(NothingMeasuredError, match="openrouter 503: No allowed providers") as raised:
        await go()
    assert raised.value.total == 3 and len(drive.results) == 3
    assert all(classify_result(result) is ResultOutcome.INFRA_EXCLUDE for result in drive.results)


async def test_a_run_its_cost_cap_stopped_is_budget_stopped_even_when_every_cell_it_ran_was_declined() -> None:
    """The cap stops it before its matrix ends, so it ends ``budget_stopped``; it is never relabelled ``failed``."""
    cap = EvalRunCostCap("toy-run", 0.001, enabled=True)
    drive, go = off_loop(_drive, _declined_after_billing, n_cases=3, cap=cap)
    with pytest.raises(BudgetStoppedError):
        await go()
    assert 1 <= len(drive.results) < 3, "the cap stopped the run before its last cell"
    assert all(result.infra_error is not None for result in drive.results)


class _RigFailsToPrepareKind(ToyExtractorKind):
    """A toy extractor whose preparation meets a rig fault on its first cell only: a broken corpus, or ``fault``."""

    def __init__(self, *args: Any, fault: ApparatusError | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.prepared = 0
        self.fault = fault or ApparatusError("the delivery corpus for this case does not rebuild")

    async def prepare(
        self,
        *,
        subject_snapshot: SubjectSnapshot | None,
        variant_config: VariantConfig,
        world_seed: WorldSeed,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: WorldSession | None,
    ) -> ToyExtractorInstance:
        self.prepared += 1
        if self.prepared == 1:
            raise self.fault
        return await super().prepare(
            subject_snapshot=subject_snapshot,
            variant_config=variant_config,
            world_seed=world_seed,
            span_window=span_window,
            cassettes=cassettes,
            world=world,
        )


async def test_an_apparatus_fault_in_prepare_excludes_that_cell_and_the_run_goes_on() -> None:
    drive = await _driven(
        lambda world: _RigFailsToPrepareKind(client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS),
        n_cases=2,
    )

    assert sorted(result.termination for result in drive.results) == ["apparatus_failed", "completed"]
    (faulted,) = [result for result in drive.results if result.termination == "apparatus_failed"]
    assert faulted.infra_error == "apparatus: ApparatusError: the delivery corpus for this case does not rebuild"
    assert faulted.usage == []
    assert classify_result(faulted) is ResultOutcome.INFRA_EXCLUDE


class _HostReplayMiss(ReplayMiss):
    """A host's own replay, which raises the engine's ``ReplayMiss`` for a call its recording does not hold."""


async def test_a_host_s_own_replay_miss_out_of_prepare_fails_the_run_naming_the_call() -> None:
    """A miss met while the cell is prepared (a host's own replay, seeding its candidate) is a recording that cannot
    serve the run, as one out of ``invoke`` is: the cell is recorded apparatus_failed naming the call, never excluded
    alone, and the run raises the miss rather than going on to the next cell."""
    miss = _HostReplayMiss("the host's replay holds no seed call for case doc-01 (call 0, key 0123456789ab)")
    drive, go = off_loop(
        _drive,
        lambda world: _RigFailsToPrepareKind(
            client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS, fault=miss
        ),
        n_cases=2,
    )

    with pytest.raises(_HostReplayMiss, match="holds no seed call for case doc-01"):
        await go()

    (faulted,) = drive.results
    assert faulted.termination == "apparatus_failed"
    assert faulted.infra_error == f"apparatus: _HostReplayMiss: {miss}"
    assert faulted.usage == []


#: The lookup the kind below asks, in the words the scripted judge answers by.
_LOOKUP_SYSTEM = f'Look up the vendor: the single key "{FAITHFULNESS_DIM}".'


class _OtherModelJudge(_ScriptedJudge):
    """Answers every call as a model other than the one a recording already holds."""

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, str] | None = None
    ) -> ToyJudgeCompletion:
        reply = await super().generate(system=system, user=user, response_format=response_format)
        return dataclasses.replace(reply, model="toy/another-model")


class _RecordsALookupKind(ToyExtractorKind):
    """A toy extractor that, before it extracts, asks a model a lookup through a recording client in record mode
    (what ``THREETEARS_EVALS_RECORD=1`` runs), after a first call it has already paid for and reported through the sink."""

    def __init__(self, *args: Any, recorder: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.recorder = recorder

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        sink.report_progress(
            lambda: CandidateOutput(
                telemetry=CandidateTelemetry(
                    usage=[RoleUsage(role="candidate", cost_usd=_SPENT_BEFORE_THE_FAULT, call_count=1)]
                ),
            )
        )
        await self.recorder.generate(system=_LOOKUP_SYSTEM, user=test_case.id)
        return await super().invoke(instance, test_case, sink)


async def test_a_refusal_while_recording_fails_the_run_with_its_cell_and_spend_recorded(tmp_path: Path) -> None:
    """A recording run (``THREETEARS_EVALS_RECORD=1``) whose recording refuses a call it was sent (here: the file holds another
    model's calls) fails at the refusal, as a replay miss does (the #1162 ruling, extended to recording runs): a
    recording missing that call would fail its first replay anyway, and every cell after the refusal would be spend
    the recording cannot keep. The cell is recorded apparatus_failed naming the refusal, with what it had spent."""
    recording = tmp_path / "lookups.jsonl"
    async with RecordedCompletions.record(
        _ScriptedJudge(default=_scored(FAITHFULNESS_DIM)), recording, settings=None
    ) as recorder:
        await recorder.generate(system=_LOOKUP_SYSTEM, user="an earlier case")
    onto = RecordedCompletions.record(_OtherModelJudge(default=_scored(FAITHFULNESS_DIM)), recording, settings=None)
    drive, go = off_loop(
        _drive,
        lambda world: _RecordsALookupKind(
            client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS, recorder=onto
        ),
        n_cases=2,
    )

    with pytest.raises(RecordingRefused, match="a recording holds one model at one temperature"):
        await go()

    (faulted,) = drive.results
    assert faulted.termination == "apparatus_failed"
    assert faulted.infra_error is not None and faulted.infra_error.startswith("apparatus: RecordingRefused: recording ")
    assert "toy/another-model" in faulted.infra_error
    assert faulted.cost_usd == _SPENT_BEFORE_THE_FAULT


async def test_a_run_whose_every_cell_the_rig_excluded_fails_after_recording_them_all() -> None:
    """Every cell is still recorded; then the run fails, because it measured nothing."""
    documents = [case.variation_params[DOCUMENT_PARAM] for case in toyhost_test_cases(toyhost_template())]
    drive, go = off_loop(_drive, _breaking_on(*documents), n_cases=2)

    with pytest.raises(EveryCellApparatusFailedError, match="every one of the run's 2 cell") as raised:
        await go()

    assert raised.value.total == 2
    assert "seeded payload no longer rebuilds" in str(raised.value)
    assert [result.termination for result in drive.results] == ["apparatus_failed", "apparatus_failed"]


# =============================================================================
# A deadline in the judge phase keeps what the cell paid for, and a re-judge recovers it
# =============================================================================

_SECOND_DIM = "extraction.vendor_named"


def _two_dim_template() -> EvalTemplate:
    template = toyhost_judged_template()
    return template.model_copy(
        update={
            "rubric": [
                *template.rubric,
                RubricDim(
                    name=_SECOND_DIM,
                    description="the vendor is named as the invoice names it",
                    scale="ordinal",
                    judge="builtin",
                ),
            ]
        }
    )


async def test_a_deadline_in_the_judge_phase_keeps_the_evidence_and_the_scores_that_came_back() -> None:
    judge = _ScriptedJudge(replies={FAITHFULNESS_DIM: _scored(FAITHFULNESS_DIM, 5)}, hangs={_SECOND_DIM})

    drive = await _driven(judge=judge, template=_two_dim_template(), cell_timeout_s=0.3)

    (result,) = drive.results
    assert result.termination == "cell_timeout"
    # The score that came back is on the record, with its call's spend.
    assert [(score.dim, score.score) for score in result.rubric_scores] == [(FAITHFULNESS_DIM, 5)]
    (judge_row,) = [row for row in result.usage if row.role == "judge"]
    assert judge_row.call_count == 1
    # The dim the deadline cut off is the judge's failure, named; the candidate's finished work is not.
    assert result.judge_error is not None and result.judge_error.startswith(f"{_SECOND_DIM}: did not finish")
    assert "cell timeout while waiting on the judge" in result.judge_error
    assert result.infra_error is None and result.candidate_error is None
    assert classify_result(result) is ResultOutcome.INFRA_EXCLUDE
    # What the judge read is kept, so it can be sent again.
    trace = off_loop(drive.trace, result)
    assert trace is not None and trace.judge_evidence is not None
    assert trace.judged_artifact is JudgedArtifact.DOCUMENT


async def test_a_cell_whose_judging_the_deadline_cut_is_recovered_by_a_rejudge_of_the_unfinished_dim() -> None:
    judge = _ScriptedJudge(replies={FAITHFULNESS_DIM: _scored(FAITHFULNESS_DIM, 5)}, hangs={_SECOND_DIM})
    drive = await _driven(judge=judge, template=_two_dim_template(), cell_timeout_s=0.3)
    (result,) = drive.results
    judge.hangs.clear()
    judge.replies[_SECOND_DIM] = _scored(_SECOND_DIM, 3)
    judge.calls.clear()

    rejudged = await rejudge_result(drive.host, result.id, drive.scope_id)

    assert judge.calls == [_SECOND_DIM], "only the dim the deadline cut off is asked again"
    assert [(score.dim, score.score) for score in rejudged.rubric_scores] == [(FAITHFULNESS_DIM, 5), (_SECOND_DIM, 3)]
    assert rejudged.judge_error is None
    assert classify_result(rejudged) is ResultOutcome.OK


# =============================================================================
# A judge completion breaking the protocol is the host's defect, and fails the run
# =============================================================================


async def test_a_judge_completion_carrying_no_temperature_fails_the_run_naming_the_conformance_check() -> None:
    """Not an error on the dim: every call through the host's client returns the same type, so every cell would. The
    judge prices its calls, so the phase is admitted whole under the cap and its two calls go out side by side."""
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM), temperatureless=1, then_hang=True, ceiling_usd=0.001)
    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive, go = off_loop(_drive, judge=judge, template=_two_dim_template(), cell_timeout_s=30, cap=cap)

    with pytest.raises(CompletionProtocolDefect, match="check_completion_conformance") as raised:
        await go()

    assert isinstance(raised.value, TypeError), "a caller catching TypeError still catches it"
    assert raised.value.member == "temperature"
    # The run stopped on the defect: the sibling dim's call, still waiting, was cancelled rather than awaited
    # to the cell's deadline.
    assert len(judge.calls) == 2
    # And what the cell was billed is counted: it is recorded excluded, the defect's billed judge call on it
    # beside the candidate's spend, and the run's cost cap summed it.
    (result,) = drive.results
    assert result.termination == "apparatus_failed"
    assert result.infra_error is not None and "CompletionProtocolDefect" in result.infra_error
    (judge_row,) = [row for row in result.usage if row.role == "judge"]
    assert judge_row.call_count == 1 and judge_row.cost_usd == pytest.approx(0.0004)
    assert any(row.role == "candidate" for row in result.usage)
    assert result.cost_usd is not None and cap.accumulated_usd == pytest.approx(result.cost_usd)


async def test_an_unpriced_judge_s_defective_completion_fails_the_run_before_its_next_call_is_sent() -> None:
    """The same defect from a judge that cannot price its calls, under an enforcing cap: its phase is asked one call at
    a time, so the defect fails the run before the sibling dim's call is sent. One call is paid for, and counted."""
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM), temperatureless=1, then_hang=True)
    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive, go = off_loop(_drive, judge=judge, template=_two_dim_template(), cell_timeout_s=30, cap=cap)

    with pytest.raises(CompletionProtocolDefect, match="check_completion_conformance"):
        await go()

    assert len(judge.calls) == 1, "the sibling dim's call was never sent"
    (result,) = drive.results
    assert result.termination == "apparatus_failed"
    (judge_row,) = [row for row in result.usage if row.role == "judge"]
    assert judge_row.call_count == 1 and judge_row.cost_usd == pytest.approx(0.0004)
    assert result.cost_usd is not None and cap.accumulated_usd == pytest.approx(result.cost_usd)


async def test_a_running_cell_beside_the_defect_ends_as_a_run_stopping_cell_s_siblings_do() -> None:
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM), temperatureless=1, then_hang=True)
    drive, go = off_loop(_drive, judge=judge, n_cases=2, max_concurrent_cells=2, cell_timeout_s=30)

    with pytest.raises(CompletionProtocolDefect):
        await go()

    # The sibling was waiting on its judge when the defect stopped the run: cancelled, its spend recorded; the
    # defect's own cell is recorded too, with what it was billed.
    assert sorted(result.termination for result in drive.results) == ["apparatus_failed", "cancelled"]


async def test_a_replayed_scoring_judge_whose_recording_misses_fails_the_run_naming_the_call(tmp_path: Path) -> None:
    """The judge replays a recording that holds none of the prompts this run asks, as after the page it reads moved.

    It once failed the dim with the miss's text withheld, excluding the result, so a replay read on fewer judgments in
    silence. A judge the rig cannot serve now fails the run, as a protocol defect does (owner ruling, #1162): the
    cell is recorded excluded, naming the call, and the run raises the miss."""
    recording = tmp_path / "judge.jsonl"
    async with RecordedCompletions.record(
        _ScriptedJudge(default=_scored(FAITHFULNESS_DIM)), recording, settings=None
    ) as recorder:
        await recorder.generate(system=f'A prompt this run never asks: the single key "{FAITHFULNESS_DIM}".', user="x")
    replay = RecordedCompletions.replay(recording, settings=None)
    drive, go = off_loop(_drive, judge=replay, template=_two_dim_template(), cell_timeout_s=30)

    with pytest.raises(RecordingRefused, match=r"no call is recorded for the prompt .+ \(call 0, key [0-9a-f]{12}\)"):
        await go()

    (result,) = drive.results
    assert result.termination == "apparatus_failed"
    assert result.infra_error is not None and "RecordingRefused" in result.infra_error
    assert "no call is recorded for the prompt" in result.infra_error and str(recording) in result.infra_error


@dataclass(frozen=True)
class _ResentCompletion(ToyJudgeCompletion):
    """A judge reply whose first send broke before any response began and was sent again, as the shipped client
    counts it: the provider may have billed that send too."""

    maybe_billed_sends: int = 1


@dataclass
class _ResendingJudge(_ScriptedJudge):
    """Every call's first send dropped before a response, then answered: each reply counts the dropped send."""

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, str] | None = None
    ) -> ToyJudgeCompletion:
        reply = await super().generate(system=system, user=user, response_format=response_format)
        return _ResentCompletion(**dataclasses.asdict(reply))


async def test_a_judge_send_that_may_have_been_billed_twice_is_on_its_row_and_in_the_cap() -> None:
    """The row's cost holds the answered call alone and counts the dropped send beside it; the cap counts the dropped
    send at its call's own price, so a run never ends past its cap by what no row could state."""
    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive = await _driven(judge=_ResendingJudge(default=_scored(FAITHFULNESS_DIM), ceiling_usd=0.001), cap=cap)

    (result,) = drive.results
    judge_rows = [row for row in result.usage if row.role == "judge"]
    assert judge_rows and all(row.maybe_billed_sends == row.call_count for row in judge_rows)
    assert all(row.maybe_billed_sends is None for row in result.usage if row.role != "judge")
    judged = sum(row.cost_usd or 0.0 for row in judge_rows)
    assert result.cost_usd is not None and judged > 0
    assert cap.accumulated_usd == pytest.approx(result.cost_usd + judged)


class _EvidencelessKind(ToyExtractorKind):
    """A judged toy extractor that bills its candidate call and then hands back its output with no judge evidence."""

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        answered = await super().invoke(instance, test_case, sink)
        return answered.model_copy(update={"judge_evidence": None})


async def test_a_run_failed_by_a_kind_s_defect_still_counts_what_the_cell_was_billed() -> None:
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM))
    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive, go = off_loop(
        _drive,
        lambda world: _EvidencelessKind(
            client=ScriptedExtractionClient(), world=world, judged=True, goal_checks=_TOY_CHECKS
        ),
        judge=judge,
        cap=cap,
    )

    with pytest.raises(CandidateKindDefect):
        await go()

    assert judge.calls == [], "nothing is judged on a defect"
    (result,) = drive.results
    assert result.termination == "apparatus_failed"
    assert result.infra_error is not None and "CandidateKindDefect" in result.infra_error
    (candidate_row,) = [row for row in result.usage if row.role == "candidate"]
    assert candidate_row.cost_usd is not None and candidate_row.cost_usd > 0
    assert result.cost_usd is not None and cap.accumulated_usd == pytest.approx(result.cost_usd)


@pytest.mark.expect_contained(
    TypeError,
    why="the test drives a judge completion with no temperature: the job fails on CompletionProtocolDefect, a TypeError, which it asserts",
)
async def test_a_run_failed_by_a_judge_completion_s_defect_says_so_where_an_operator_reads_it() -> None:
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM), temperatureless=1)
    _, go = off_loop(_drive, judge=judge)
    storage = InMemoryRunStore()
    manager = EvalJobManager(storage)
    run = make_eval_run()

    async def work(progress: Any) -> None:
        await go()

    await manager.start_group([(run, work, None)])
    await settled(manager, run.id, timeout=10)

    persisted = storage.runs[run.id]
    assert persisted.status == "failed"
    assert any("check_completion_conformance" in detail for detail in persisted.error_details)
    await manager.shutdown()


async def test_a_provider_error_on_a_judge_call_stays_that_dim_s_error_and_the_run_completes() -> None:
    """The counterpart: a provider's failure is a judging outcome, recorded on the dim it struck.

    The run's one cell is excluded for it, and the run still completes: a judge call's error alone is recovered by a
    re-judge, so it never counts toward a run that measured nothing.
    """
    judge = _ScriptedJudge(default=_scored(FAITHFULNESS_DIM), raises={_SECOND_DIM})

    drive = await _driven(judge=judge, template=_two_dim_template())

    (result,) = drive.results
    assert [score.dim for score in result.rubric_scores] == [FAITHFULNESS_DIM]
    assert result.judge_error is not None and result.judge_error.startswith(f"{_SECOND_DIM}: ")
    assert "LLM call failed: RuntimeError" in result.judge_error


# =============================================================================
# NOTE — a cancel mid-cell keeps the cell's spend
# =============================================================================


class _StillWorkingKind(ToyExtractorKind):
    """A toy extractor that has paid for a call, reports it, and is still working when the run is cancelled."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.working = asyncio.Event()

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        sink.report_progress(
            lambda: CandidateOutput(
                telemetry=CandidateTelemetry(
                    usage=[
                        RoleUsage(
                            role="candidate",
                            model=instance.model,
                            cost_usd=_SPENT_BEFORE_THE_FAULT,
                            price_source="toyhost_script",
                            call_count=1,
                        )
                    ],
                )
            )
        )
        self.working.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the run is cancelled during this wait")


async def test_a_cancel_mid_cell_records_the_cells_spend_before_ending_the_run() -> None:
    kinds: list[_StillWorkingKind] = []

    def kind_for(world: WorldRegistry) -> ToyExtractorKind:
        kinds.append(_StillWorkingKind(client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS))
        return kinds[-1]

    drive, go = off_loop(_drive, kind_for, n_cases=2)
    running = asyncio.ensure_future(go())
    await kinds[0].working.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running

    (result,) = drive.results
    assert result.termination == "cancelled"
    assert result.cost_usd == _SPENT_BEFORE_THE_FAULT
    assert [row.cost_usd for row in result.usage] == [_SPENT_BEFORE_THE_FAULT]
    assert result.infra_error is not None and "cancelled with its run" in result.infra_error
    assert classify_result(result) is ResultOutcome.INFRA_EXCLUDE


class _UnreadableProgressKind(ToyExtractorKind):
    """A toy extractor whose reading of what it had done so far raises, so a cell cut short in it cannot be recorded."""

    def __init__(self, *args: Any, cut: Callable[[], None], **kwargs: Any) -> None:
        """Call ``cut`` once the cell is running: raise the interrupt there, or tell the test to cancel."""
        super().__init__(*args, **kwargs)
        self._cut = cut

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        def unreadable() -> CandidateOutput:
            raise RuntimeError("the kind could not say what it had done")

        sink.report_progress(unreadable)
        self._cut()
        await asyncio.Event().wait()
        raise AssertionError("unreachable: the cell is cut during this wait")


def _unreadable(cut: Callable[[], None]) -> KindFor:
    return lambda world: _UnreadableProgressKind(
        client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS, cut=cut
    )


def _contained_errors(caplog: pytest.LogCaptureFixture, what: str) -> list[BaseException]:
    """The failures recorded at error level under a line saying ``what``."""
    return [
        record.exc_info[1]
        for record in caplog.records
        if record.levelno == logging.ERROR
        and what in record.getMessage()
        and record.exc_info is not None
        and record.exc_info[1] is not None
    ]


async def test_a_cancelled_cell_that_cannot_be_recorded_still_leaves_as_the_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run was asked to stop: a kind that cannot say what its cut cell had done must not turn that into a failure."""
    working = asyncio.Event()
    drive, go = off_loop(_drive, _unreadable(working.set))
    running = asyncio.ensure_future(go())
    await working.wait()
    running.cancel("the operator stopped it")

    with pytest.raises(asyncio.CancelledError) as left:
        await running

    assert left.value.args == ("the operator stopped it",), "the cancel itself, not one made in its place"
    (failed,) = _contained_errors(caplog, "a cancelled cell of run")
    assert left.value.__cause__ is failed and str(failed) == "the kind could not say what it had done"
    assert drive.results == []


def test_an_interrupted_cell_that_cannot_be_recorded_still_leaves_as_the_interrupt(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """On a loop of its own, as a host's is: a Ctrl+C leaves the loop it lands on."""
    pressed = KeyboardInterrupt()

    def press() -> None:
        raise pressed

    drive, go = _drive(_unreadable(press))

    with pytest.raises(KeyboardInterrupt) as left:
        asyncio.run(go())

    assert left.value is pressed
    (failed,) = _contained_errors(caplog, "an interrupted cell of run")
    assert pressed.__cause__ is failed and str(failed) == "the kind could not say what it had done"
    assert drive.results == []


async def test_a_cancelled_cell_whose_spend_cannot_be_counted_still_leaves_as_a_cancel(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cut cell is saved, then counting its spend fails: the run still ends cancelled, the failure its cause."""

    class _UncountableCap(EvalRunCostCap):
        def record(self, cost_usd: float | None) -> None:
            raise RuntimeError("the spend could not be counted")

    kinds: list[_StillWorkingKind] = []

    def kind_for(world: WorldRegistry) -> ToyExtractorKind:
        kinds.append(_StillWorkingKind(client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS))
        return kinds[-1]

    drive, go = off_loop(_drive, kind_for, cap=_UncountableCap("run", 1.0, enabled=True))
    running = asyncio.ensure_future(go())
    await kinds[0].working.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError) as left:
        await running

    (failed,) = _contained_errors(caplog, "a cut cell of run")
    assert left.value.__cause__ is failed and str(failed) == "the spend could not be counted"
    (result,) = drive.results
    assert result.termination == "cancelled"


# =============================================================================
# Unpriced spend is a state, never zero
# =============================================================================


class _PartlyUnpricedKind(ToyExtractorKind):
    """A toy extractor whose client priced its first call and reported no price for its second.

    A local model, or a client that prices nothing, reports ``cost_usd=None``; the provider port
    allows it. The kind folds its calls the way every kind does, through a usage ledger.
    """

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        ledger = RoleUsageLedger(role="candidate")
        for cost in (0.003, None):
            ledger.add(
                model=instance.model, prompt_tokens=200, completion_tokens=30, reasoning_tokens=None, cost_usd=cost
            )
        session = instance.world_session
        # It emitted nothing, and grades the template's checks over that, as every kind grades them.
        graded = grade_goal_checks(
            self.goal_checks,
            ledger=CallLedger(),
            end_state=await session.end_state(),
            fired=session.fired,
            variation=test_case.variation_params,
            world=session.registry,
        )
        return CandidateOutput(
            output=[{"fields": {}}], mechanical_facts=graded, telemetry=CandidateTelemetry(usage=ledger.rows())
        )


def _partly_unpriced(world: WorldRegistry) -> ToyExtractorKind:
    return _PartlyUnpricedKind(client=ScriptedExtractionClient(), world=world, goal_checks=_TOY_CHECKS)


async def test_a_cell_whose_model_call_went_unpriced_costs_unknown_not_its_priced_part() -> None:
    drive = await _driven(_partly_unpriced)

    (result,) = drive.results
    (row,) = result.usage
    assert row.call_count == 2
    assert row.cost_usd is None, "a row holding an unpriced call cannot claim the priced call's dollars as its own"
    assert result.cost_usd is None


async def test_an_unpriced_judge_makes_the_cells_cost_unknown_while_its_candidate_stays_priced() -> None:
    drive = await _driven(judge=_ScriptedJudge(default=_scored(FAITHFULNESS_DIM), cost_usd=None))

    (result,) = drive.results
    rows = {row.role: row for row in result.usage}
    assert rows["candidate"].cost_usd is not None
    assert rows["judge"].cost_usd is None
    assert result.cost_usd is None


async def test_a_priced_cell_still_sums_its_rows() -> None:
    """The accepting side: every call priced, the cell's cost is their sum."""
    drive = await _driven(judge=_ScriptedJudge(default=_scored(FAITHFULNESS_DIM)))

    (result,) = drive.results
    assert result.cost_usd is not None
    assert result.cost_usd == pytest.approx(sum(row.cost_usd or 0.0 for row in result.usage))
    assert all(row.cost_usd is not None for row in result.usage)


async def test_a_capped_run_stops_on_its_first_unpriced_cell_however_far_below_its_ceiling() -> None:
    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive, go = off_loop(_drive, _partly_unpriced, n_cases=3, cap=cap)

    with pytest.raises(BudgetStoppedError, match="could not be priced") as stopped:
        await go()

    assert stopped.value.completed == 1
    assert stopped.value.breach is not None and stopped.value.breach.unpriced_results == 1
    assert len(drive.results) == 1, "the cell that went unpriced is kept, and no further cell was launched"


async def test_an_uncapped_run_carries_on_through_unpriced_cells_and_counts_them() -> None:
    cap = EvalRunCostCap("toy-run", 100.0, enabled=False)
    drive = await _driven(_partly_unpriced, n_cases=3, cap=cap)

    assert len(drive.results) == 3
    assert cap.unpriced_results == 3


# --- a conversation's simulator spend, against the run's cost cap between cells ---------------------

#: What each scripted simulator call costs here.
_SIMULATOR_CALL_USD = 0.001


class _ConversingKind(ToyExtractorKind):
    """A toy extractor that holds a one-actor conversation first, its simulator calls priced at a tenth of a cent.

    The conversation runs through the engine's own loop with the cell's own sink, as a product's conversing kind
    would run it; its spend lands on the simulator row, and the run's cap is read between cells.
    """

    def __init__(
        self,
        *args: Any,
        simulator_cost_usd: float | None = _SIMULATOR_CALL_USD,
        announces: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.simulator_cost_usd = simulator_cost_usd
        #: Whether it announces each candidate turn to its world (``at_turn``), as a kind under a
        #: perturbation schedule must.
        self.announces = announces
        self.tables: list[ScriptedTable] = []

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        driver = TurnDriver(conversation=ConversationSpec(actors=[actor("a")], max_turns=5), variation={})
        table = ScriptedTable(lines={"a": [f"a{n}" for n in range(1, 6)]}, cost_usd=self.simulator_cost_usd)
        self.tables.append(table)
        answered: list[str] = []

        async def answer(round_turns: Any) -> CandidateTurn:
            if self.announces:
                await instance.world_session.at_turn(len(answered) + 1)
            answered.append(round_turns[-1].content)
            return CandidateTurn(content=f"answer {len(answered)}")

        async def post(_turn: SimulatorTurn) -> None:
            return None

        stop = await drive_conversation(driver, answer, post, llm=table, sink=sink)
        simulator = RoleUsageLedger(role="simulator")
        driver.fold_usage(simulator)
        return CandidateOutput(
            output=[{"answered": answered}], telemetry=CandidateTelemetry(usage=simulator.rows()), stop_cause=stop
        )


def _conversing(world: WorldRegistry) -> ToyExtractorKind:
    return _ConversingKind(client=ScriptedExtractionClient(), world=world, goal_checks=())


def _no_goal_checks() -> EvalTemplate:
    """The toy template with no goal checks: a conversing kind answers lines and grades no extraction, and the
    runner holds every kind to grading each check its template declares."""
    return toyhost_template().model_copy(update={"goal_state_checks": []})


async def test_a_conversation_runs_whole_past_the_runs_cap_and_the_run_stops_before_its_next_cell() -> None:
    """Two and a half calls' worth of cap: the first cell crosses it and is not cut short; no second cell starts."""
    cap = EvalRunCostCap("toy-run", 2.5 * _SIMULATOR_CALL_USD, enabled=True)
    drive, go = off_loop(_drive, _conversing, n_cases=3, cap=cap, template=_no_goal_checks())

    with pytest.raises(BudgetStoppedError, match="stopped by its cost cap") as stopped:
        await go()

    assert stopped.value.completed == 1, "no cell was launched after the one that reached the cap"
    (stop,) = stopped.value.stops
    assert stop.currency == "cost_usd"
    assert stop.landed_at_stop == pytest.approx(5 * _SIMULATOR_CALL_USD)
    assert stop.landed_final == pytest.approx(5 * _SIMULATOR_CALL_USD)
    assert (stop.cells_in_flight, stop.cells_not_started) == (0, 2)
    (result,) = drive.results
    assert result.stop_cause is ConversationStopCause.MAX_TURNS, "the conversation ran to its own end"
    assert classify_result(result) is ResultOutcome.OK, "a cell is measured whole or never begun"
    assert result.runner_error is None
    (row,) = [row for row in result.usage if row.role == "simulator"]
    assert row.call_count == 5
    assert row.cost_usd == pytest.approx(5 * _SIMULATOR_CALL_USD)


async def test_the_cap_reached_in_the_last_cell_ends_the_run_completed() -> None:
    """No cell is left to keep from starting, so nothing is stopped: the run is whole, past its cap."""
    cap = EvalRunCostCap("toy-run", 2.5 * _SIMULATOR_CALL_USD, enabled=True)
    drive = await _driven(_conversing, n_cases=1, cap=cap, template=_no_goal_checks())

    (result,) = drive.results
    assert classify_result(result) is ResultOutcome.OK


async def test_a_cell_under_a_perturbation_schedule_reaches_its_first_turn_whatever_the_cap_holds() -> None:
    """Half a call's worth of cap: the first utterance crosses it, and the candidate still answers and is perturbed."""
    template = _no_goal_checks()
    template = template.model_copy(
        update={"world_seed": template.world_seed.model_copy(update={"ambient_perturbation_turns": [1]})}
    )
    cap = EvalRunCostCap("toy-run", 0.5 * _SIMULATOR_CALL_USD, enabled=True)

    def announcing(world: WorldRegistry) -> ToyExtractorKind:
        return _ConversingKind(client=ScriptedExtractionClient(), world=world, goal_checks=(), announces=True)

    drive, go = off_loop(_drive, announcing, n_cases=2, cap=cap, template=template)

    with pytest.raises(BudgetStoppedError, match="stopped by its cost cap") as stopped:
        await go()

    assert stopped.value.completed == 1
    (result,) = drive.results
    assert result.stop_cause is ConversationStopCause.MAX_TURNS
    assert classify_result(result) is ResultOutcome.OK
    assert [event.turn for event in result.world_events or [] if event.kind == "ambient"] == [1]


async def test_an_announcing_conversation_under_a_schedule_is_perturbed_before_its_first_answer() -> None:
    """The accepting side of the test above: uncapped, the same kind reaches turn 1 and the perturbation applies."""
    template = _no_goal_checks()
    template = template.model_copy(
        update={"world_seed": template.world_seed.model_copy(update={"ambient_perturbation_turns": [1]})}
    )

    def announcing(world: WorldRegistry) -> ToyExtractorKind:
        return _ConversingKind(client=ScriptedExtractionClient(), world=world, goal_checks=(), announces=True)

    drive = await _driven(announcing, n_cases=1, template=template)

    (result,) = drive.results
    assert result.stop_cause is ConversationStopCause.MAX_TURNS
    assert [event.turn for event in result.world_events or [] if event.kind == "ambient"] == [1]


async def test_an_unpriced_simulator_call_does_not_cut_a_capped_conversation_short_and_stops_the_run_after_it() -> None:
    kinds: list[_ConversingKind] = []

    def unpriced(world: WorldRegistry) -> ToyExtractorKind:
        kind = _ConversingKind(client=ScriptedExtractionClient(), world=world, goal_checks=(), simulator_cost_usd=None)
        kinds.append(kind)
        return kind

    cap = EvalRunCostCap("toy-run", 100.0, enabled=True)
    drive, go = off_loop(_drive, unpriced, n_cases=2, cap=cap, template=_no_goal_checks())

    with pytest.raises(BudgetStoppedError, match="could not be priced") as stopped:
        await go()
    (table,) = kinds[0].tables
    assert table.utterance_calls == ["a"] * 5, "the conversation ran to its turn budget"
    (result,) = drive.results
    assert result.stop_cause is ConversationStopCause.MAX_TURNS
    (stop,) = stopped.value.stops
    assert (stop.unpriced_results, stop.cells_not_started) == (1, 1)


async def test_an_uncapped_conversation_runs_to_its_turn_budget() -> None:
    """The accepting side: with enforcement off the same conversation is bounded by its structure alone."""
    cap = EvalRunCostCap("toy-run", 2.5 * _SIMULATOR_CALL_USD, enabled=False)
    drive = await _driven(_conversing, n_cases=1, cap=cap, template=_no_goal_checks())

    (result,) = drive.results
    assert result.stop_cause is ConversationStopCause.MAX_TURNS
    assert classify_result(result) is ResultOutcome.OK
    (row,) = [row for row in result.usage if row.role == "simulator"]
    assert row.call_count == 5


def test_the_program_budget_leaves_unpriced_spend_out_of_its_dollars_and_counts_it() -> None:
    run = make_eval_run(status="completed")
    results = [
        make_eval_result(eval_run_id=run.id, cost_usd=0.10),
        make_eval_result(eval_run_id=run.id, cost_usd=None),
    ]

    budget = compute_program_budget([run], results)

    assert budget.total_cost_usd == pytest.approx(0.10)
    assert budget.n_unpriced == 1
    (row,) = budget.runs
    assert (row.n_results, row.n_unpriced) == (2, 1) and row.cost_usd == pytest.approx(0.10)


def test_an_orphaned_runs_unpriced_spend_is_counted_beside_its_dollars() -> None:
    run = make_eval_run(status="completed")
    results = [make_eval_result(eval_run_id=run.id, cost_usd=0.10), make_eval_result(eval_run_id=run.id, cost_usd=None)]

    orphans = compute_orphaned_runs([run], results, [])

    assert orphans.orphaned_cost_usd == pytest.approx(0.10)
    assert orphans.n_unpriced == 1
    assert orphans.orphaned_runs[0].n_unpriced == 1


def test_a_cost_estimate_draws_on_priced_history_and_counts_what_it_left_out() -> None:
    run = make_eval_run(status="completed", candidate_model="sonnet")
    results = [
        make_eval_result(eval_run_id=run.id, scope_id=run.scope_id, model="sonnet", cost_usd=0.20),
        make_eval_result(eval_run_id=run.id, scope_id=run.scope_id, model="sonnet", cost_usd=None),
    ]

    (cell,) = compute_estimate_cost(
        [run], results, models=["sonnet"], k_runs=1, n_test_cases=1, profile=toyhost_profile()
    ).cells

    assert cell.n_historical == 1
    assert cell.mean_cost_per_observation == pytest.approx(0.20), "an unpriced result is not a zero in the mean"
    assert cell.n_unpriced_historical == 1


def test_the_analysis_bundle_counts_unpriced_results_and_never_reads_their_rows_as_their_cost() -> None:
    """The rows decompose a cost; with the cost unknown, their priced part must not stand in for it."""
    from threetears.evals.schema.models import RoleUsage as Row

    run = make_eval_run(status="completed")
    results = [
        make_eval_result(
            eval_run_id=run.id,
            test_case_id=f"tc-{i}",
            cost_usd=None,
            usage=[Row(role="candidate", model="m"), Row(role="judge", model="j", cost_usd=0.01, price_source="p")],
        )
        for i in range(2)
    ]
    campaign = make_campaign(
        scope_id=run.scope_id,
        name="c",
        subject_id=run.subject_snapshot.subject_id,
        subject_kind="s",
        behavior="b",
        run_ids=[run.id],
        created_by="test:fixture",
    )

    bundle = assemble_context_bundle(
        campaign, storage=ToyhostStorage([run], {run.id: results}), profile=toyhost_profile()
    )

    (summary,) = bundle.run_summaries
    assert summary.n_cost_unpriced == 2
    assert summary.cost_usd == 0.0
    assert "cost_usd" not in {measure.name for measure in bundle.telemetry.measures.measures}


def test_a_judged_cell_states_what_the_arm_costs_apart_from_what_measuring_it_cost() -> None:
    """$0.02 of candidate and $0.05 of judge a result: the arm costs $0.02 a reply, and the scoreboard says so."""
    from threetears.evals.analysis.bundle.surface import bundle_decision_surface
    from threetears.evals.schema.models import RoleUsage as Row

    run = make_eval_run(status="completed")
    results = [
        make_eval_result(
            eval_run_id=run.id,
            test_case_id=f"tc-{i}",
            cost_usd=0.07,
            usage=[
                Row(role="candidate", model="m", cost_usd=0.02, price_source="p"),
                Row(role="judge", model="j", cost_usd=0.05, price_source="p"),
            ],
        )
        for i in range(3)
    ]
    campaign = make_campaign(
        scope_id=run.scope_id,
        name="c",
        subject_id=run.subject_snapshot.subject_id,
        subject_kind="s",
        behavior="b",
        run_ids=[run.id],
        created_by="test:fixture",
    )

    bundle = assemble_context_bundle(
        campaign, storage=ToyhostStorage([run], {run.id: results}), profile=toyhost_profile()
    )
    surface = bundle_decision_surface(bundle)

    (cell,) = surface.cells
    means = {measure.name: measure.mean for measure in cell.measures.measures}
    assert means["production_replicating_cost"] == pytest.approx(0.02)
    assert means["cost_usd"] == pytest.approx(0.07)
    assert surface.measures["production_replicating_cost"].merit_axis == "cost"
    (board,) = bundle.scoreboard
    assert board.reply_cost_usd == pytest.approx(0.02), "what the model costs a reply, the judge's spend apart"
    assert board.test_cost_usd == pytest.approx(0.21), "what running the test cost, every role"


def test_a_judge_kind_campaign_states_each_arms_cost_per_reply_from_the_judge_under_tests_spend() -> None:
    """#828: a judge campaign's subject is the judge, metered under the judge role with no candidate row, so its
    spend is what the arm costs a reply. The scoreboard read it as apparatus and printed a dash on every arm while
    the bundle handed the writer the same spend as ``cost_usd``; it now prints each arm's cost per 1,000 replies."""
    from threetears.evals.analysis.report import TableBlock, build_code_only_report
    from threetears.evals.kernel.judge_cases import JUDGE_KIND, JUDGE_KIND_ROLE
    from threetears.evals.schema.models import RoleUsage as Row

    spend = {"judge-small": 0.00017, "judge-large": 0.00067}
    runs = {
        model: make_eval_run(status="completed", candidate_kind=JUDGE_KIND, candidate_model=model) for model in spend
    }
    results = {
        run.id: [
            make_eval_result(
                eval_run_id=run.id,
                test_case_id=f"tc-{i}",
                model=model,
                candidate_kind=JUDGE_KIND,
                rubric_scores=[],
                cost_usd=spend[model],
                usage=[Row(role=JUDGE_KIND_ROLE, model=model, cost_usd=spend[model], price_source="p")],
            )
            for i in range(5)
        ]
        for model, run in runs.items()
    }
    (one, *_) = runs.values()
    campaign = make_campaign(
        scope_id=one.scope_id,
        name="c",
        subject_id=one.subject_snapshot.subject_id,
        subject_kind="s",
        behavior="b",
        run_ids=[run.id for run in runs.values()],
        created_by="test:fixture",
    )

    bundle = assemble_context_bundle(
        campaign, storage=ToyhostStorage(list(runs.values()), results), profile=toyhost_profile()
    )

    by_model = {board.variant_key: board.reply_cost_usd for board in bundle.scoreboard}
    assert by_model == {results[run.id][0].variant_key: pytest.approx(spend[model]) for model, run in runs.items()}, (
        "each arm's cost per reply is the judge under test's spend, as the bundle's cost_usd states it"
    )
    report = build_code_only_report(bundle, assembled_at="2026-10-17T00:00:00+00:00")
    (scoreboard,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == "scoreboard"]
    (cost,) = [column for column in scoreboard.columns if column.key == "cost"]
    assert cost.header == "Cost per 1,000 replies"
    cells = [row["cost"] for row in scoreboard.values()]
    costs = sorted(cell for cell in cells if isinstance(cell, int | float))
    assert len(costs) == len(cells) and costs == [pytest.approx(0.17), pytest.approx(0.67)]
