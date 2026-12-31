"""The engine under an :class:`~threetears.evals.quick.contract.Eval`: its arms launched as one, each cell a callable.

An eval hands over its cases, its runner (one arm, or a mapping of arms) and its graders; everything else a host would
build is built here, from the public roots, on the terms the engine already sets:

- **The kind** is :class:`CallableKind`: ``invoke`` calls the runner on the case and each function grader on what it
  returned, and reports the grades as the host's measures. It is unjudged — the graders are the grade — and seeds no
  world. A runner that calls :class:`~threetears.evals.providers.Model` reports what each call spent, and one that
  returns an :class:`~threetears.evals.quick.answer.Answer` reports its own spend beside its answer; both land as the
  cell's ``candidate`` usage row.
- **A classifier** is a runner whose answer carries a label, declared by its eval's first field grader. Each cell then
  lands the core ``match`` and ``confusion_cell`` as a classifier kind does, so the summary carries the confusion
  matrix and each label's precision, recall and F1, and the analysis derives ``accuracy``. An answer that has no
  usable label lands under :data:`~threetears.evals.quick.graders.UNUSABLE_ANSWER`, a predicted label of its own —
  and so does a runner that raised, a failure counted as a miss rather than left out of every rate.
- **A judge** is a model grading each answer on a rubric (:class:`~threetears.evals.quick.judged.Judge`). The run is
  then of :data:`JUDGED_CALLABLE_KIND`, a document kind: the template carries the rubric, each cell renders the answer
  and its case as the judge's evidence, and the engine's own judge service scores every dimension and records the
  judge's spend on the result's ``judge`` usage row, as it does for any judged run. The judge also reads the
  template's intent: the first line of the runner's docstring, else a generic sentence; the summary names which.
- **A world** (:class:`~threetears.evals.quick.world.World`) is either state the agent acts on through tools — each
  case's starting state seeded before the agent's first turn, read back after its last, and graded by goal checks
  through the engine's own world session and goal-state evaluation — or a set of lookups the agent calls, recorded
  to a file and replayed from it (:class:`~threetears.evals.quick.tools.ToolRecording`).
- **The host**, when none is given, is :func:`callable_host`: the shared sweepable core, one measure per function
  grader, the world when it has state, and the store the eval runs in. Given one, its storage and vocabulary are used:
  every function grader must already be a measure it declares, and it must declare a contract for the callable kind
  that seats no judge, simulator or spend ceiling — and, for a judged eval, a contract for the judged kind that seats
  the judge and nothing else of the engine's (:func:`~threetears.evals.quick.contract.as_host` builds one).
- **The launch** goes through :func:`~threetears.evals.run.start_run`, the path a product serving launches takes, so
  the run is assembled, stamped and identified exactly as any other run is; the call then waits for its job and reads
  the stored run back.

**The case set is content-addressed.** The template's id is a digest of the cases, and each case's id is its position
under it, so two evals over the same cases in one store share a template and their runs are runs of one scenario —
comparable in a campaign — while a different case list is a different template.
"""

from __future__ import annotations

import asyncio
import atexit
import inspect
import json
import math
import sys
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import Executor
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, cast

from pydantic import BaseModel, JsonValue

from threetears.evals.kernel.offload import drain_then_cut, run_blocking, wait_through_cancellation
from threetears.evals.kernel.campaign import CodeSince
from threetears.evals.kernel.candidate_kind import CALLABLE_KIND, JUDGED_CALLABLE_KIND
from threetears.evals.kernel.scoring import measure_catalog_of
from threetears.evals.kernel.result_condition import PROGRAMMING_ERRORS
from threetears.evals.kernel.metrics import declaration_of
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.kernel import default_job_timeout
from threetears.evals.kernel import (
    CandidateKind,
    CandidateKindDefect,
    ACCURACY_MEASURE,
    CONFUSION_CELL_MEASURE,
    JUDGE_KIND,
    MATCH_MEASURE,
    METRIC_DESCRIPTORS,
    CandidateOutput,
    CandidateTelemetry,
    CellCassettes,
    CellSink,
    CellSpanWindow,
    EvalStorage,
    MetricDescriptor,
    VariantConfig,
    WorldSession,
    confusion_cell,
)
from threetears.evals.schema import (
    DEFAULT_LAUNCH_K_RUNS,
    ClaimEvidence,
    DocumentStore,
    EvalResult,
    EvalRun,
    EvalTemplate,
    EvalTestCase,
    FailureOwner,
    JudgedArtifact,
    JudgeEvidence,
    KnownUsageRole,
    ProviderFailureDescriber,
    WorldSeed,
)
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.completion import CompletionProtocolDefect
from threetears.evals.schema.models import (
    PASS_FAIL_SCORES,
    TEMPLATE_PRESENTATION_FIELDS,
    RubricScale,
    stored_variation,
)
from threetears.evals.kernel.host import (
    SHARED_CORE,
    ApparatusError,
    ClaimReader,
    CompletionClients,
    EvalHost,
    HostProfile,
    KindContract,
    MeasureRegistry,
    Sweepable,
    SweepableRegistry,
    TemplateChecks,
    WorldRegistry,
    default_cell_timeout,
)
from threetears.evals.schema import NominalScale, SubjectSnapshot, SweepableValue, TraceSink
from threetears.evals.schema import WorldPlacement
from threetears.evals.kernel.host.sweepables import CORE_ROLES, CORE_SWEEPABLES
from threetears.evals.analysis.summary import CaseResult, EvalSummary, RoleSpend, summarize_run, summarize_runs
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.run import (
    CellContext,
    KindFactory,
    KindWiring,
    LaunchableKind,
    LaunchHost,
    LaunchRequest,
    LaunchArgument,
    LaunchGroup,
    LaunchSettings,
    RunJudge,
    StoredCell,
    StoredCells,
    TemplateField,
    UnknownSubject,
    build_judge_service,
    freeze_judge_cases,
    get_result_trace,
    launch_as_group,
    launch_run,
    list_results,
    start_run,
)
from threetears.evals.run.runner import build_judge_context
from threetears.evals.run.curation import set_run_archived
from threetears.evals.run.authoring import active_judge_config_in, refuse_undeclared_judges, refuse_unsupplied_world
from threetears.evals.run.judge import JUDGE_CALL_ATTEMPTS
from threetears.evals.run.judge_repeat import BudgetedJudgeClient, planned_judge_call
from threetears.evals.run.judge_service import JudgeService, judge_clients_for_run
from threetears.evals.run.runner import judge_dims, judge_requests
from threetears.evals.kernel.text_block import one_line
from threetears.evals.kernel.errors import NotFoundError, RefusedInput, ValidationFailedError
from threetears.evals.kernel.remedies import FIND_TEMPLATE
from threetears.evals.kernel.out_of_run import OutOfRunBudget
from threetears.evals.kernel.runner_spend import cell_spend, spent
from threetears.evals.kernel.usage_capture import blended_cost
from threetears.evals.quick.answer import Answer, Document, unwrap_answer
from threetears.evals.quick.continuation import (
    EarlierComparison,
    canonical_json,
    code_since,
    continued_sentence,
    launched_as,
    new_comparison_sentence,
    runners_changed,
)
from threetears.evals.analysis.bundle.observations import variant_key_of_run
from threetears.evals.analysis.bundle.trials import RedrawnCells, committed_order, redrawn_cells
from threetears.evals.kernel.result_condition import runs_again
from threetears.evals.quick.guardrails import Guardrail
from threetears.evals.quick.claims import Claims
from threetears.evals.quick.judged import Example, ExampleGrade, Judge, JudgeExamples, judge_evidence
from threetears.evals.quick.levers import CallableLevers, levers_model
from threetears.evals.quick.logged import Log
from threetears.evals.quick.measures import Measure
from threetears.evals.quick.graders import UNUSABLE_ANSWER, carries_field, declares_a_check, predicted_label
from threetears.evals.quick.ran import asked_of, log_record, ran_payload, record_of, shown_record
from threetears.evals.quick.source import Reading
from threetears.evals.quick.tools import CellTools, Tool, ToolRecording, ToolUsingCandidate
from threetears.evals.quick.world import (
    World,
    WorldAgent,
    WorldCellKind,
    WorldOutcome,
    WorldRunner,
    carries_a_starting_state,
    world_case_payload,
)
from threetears.evals.storage import InMemoryDocumentStore

log = get_logger(__name__)


#: The runner under test: a callable taking one case and returning its answer — usually ``async def``; a plain
#: ``def`` is called in a worker thread, and a callable returning an awaitable has it awaited.
Candidate = Callable[[Mapping[str, Any]], Awaitable[Any] | Any]

#: One grade: takes the case and the candidate's answer, returns a number (``True``/``False`` count
#: as 1 and 0). Its ``__name__`` is the measure's name, and higher is better. No scorer may take the name
#: of an engine core measure (``score``, ``f1``, ``cost_usd`` and the rest of ``METRIC_DESCRIPTORS``).
Scorer = Callable[[Mapping[str, Any], Any], float | bool]

#: A classifier's expected label for one case: takes the case, returns the label a correct answer gives.
ExpectedLabel = Callable[[Mapping[str, Any]], str]

#: The names a classifier lands (``match``, ``confusion_cell``) and the one the engine derives from them
#: (``accuracy``). No scorer may take one: it would collide with a classifier's own measure, or be read
#: under the core descriptor of a measure it is not.
_CLASSIFIER_NAMES = frozenset({MATCH_MEASURE, CONFUSION_CELL_MEASURE, ACCURACY_MEASURE})

#: The host :func:`callable_host` builds, by the id the engine prints in its logs and errors.
CALLABLE_HOST_ID = "eval"

#: The lever a comparison (an eval whose runner is a mapping of arms) names its arms on, declared by
#: ``callable_host(arms=True)``: each arm's run states its name as its level, so the report calls the arm
#: ``candidate=<name>`` rather than calling the name a model.
ARM_LEVER = "candidate"

#: The candidate model every arm of a comparison (an eval whose runner is a mapping of arms) shares when its arms
#: are named on :data:`ARM_LEVER`: the arms' names are not models, and a lever every arm shares splits none of them.
SHARED_ARM_MODEL = "callable"

#: Where a named arm's run carries its name, on its ``host_payload``, for the host's lever reader.
_ARM_PAYLOAD_KEY = "arm"

#: Where a case rides on its stored test case: verbatim, for the candidate to be handed back.
_CASE_KEY = "case"

#: Where a result carries which graded fields its answer held, on its ``kind_payload``: each field's name, and whether.
_FIELDS_PRESENT_KEY = "fields_present"

#: Where a classifier's case carries its expected label on its stored test case.
_EXPECTED_KEY = "expected"

#: The reserved case key a case's stratum is read from: the kind of case it is, never shown to the runner.
STRATUM_KEY = "stratum"

#: The reserved case key a case's starting state is read from, for a world with state; never shown to the runner.
WORLD_KEY = "world"

#: The reserved case keys: what names a case, what kind it is, and where its world starts. Each is metadata about the
#: case rather than stimulus, so none reaches the runner, a grader or the judge.
RESERVED_CASE_KEYS: frozenset[str] = frozenset({"id", STRATUM_KEY, WORLD_KEY})

#: The callable kind's contract: no overlays, no spec, and no rig seat — nothing in a eval's run is
#: graded by a model or talks to a simulated user. Without the empty seats each blank judge and simulator
#: dimension would read as an unrecoverable judge or simulator and confound every comparison of two such
#: runs. A host of the caller's own declares a contract for the callable kind on its profile too —
#: this one, or one seating apparatus of its own the runs do read — and :class:`~threetears.evals.quick.contract.Eval` refuses a host
#: that does not (:data:`CALLABLE_UNSEATED`).
CALLABLE_KIND_CONTRACT = KindContract(CALLABLE_KIND, seats=frozenset())

#: What a eval's run never has as a level of its rig, whatever host it runs in, so a callable-kind contract
#: may seat none of it: the engine's judge and simulator (by role or by any pinned dimension) — the callable kind
#: is unjudged and simulates nobody — and the spend ceiling, which is off unless a call caps it
#: (``max_cost_usd=``) and is then a condition stated beside the run: a run it stopped says so by its status, and
#: two runs under different caps measured the same candidate the same way until one stopped. A seat here would
#: make every blank such dimension an unrecoverable level, and every comparison of two eval's runs
#: ``undecided``.
CALLABLE_UNSEATED: frozenset[str] = frozenset(
    {
        *(name for role in SHARED_CORE.roles for name in (role.name, *role.pins)),
        "max_cost_usd",
    }
)


#: The judged callable kind's contract: no overlays, no spec, and the engine's judge seated — its runs are
#: graded by a model, so who judged them is part of what two of them are compared on, and a run judged by
#: another model or under other judge configs is a confound rather than a blank. Still no simulator and no
#: spend ceiling (:data:`JUDGED_CALLABLE_UNSEATED`). Declared beside :data:`CALLABLE_KIND_CONTRACT` because a
#: contract is a kind's, and the unjudged kind's empty seats are what keep its runs comparable.
JUDGED_CALLABLE_KIND_CONTRACT = KindContract(JUDGED_CALLABLE_KIND, seats=frozenset({"judge"}))

#: What a judged eval's run never has as a level of its rig: the simulator (by role or by any pinned
#: dimension) and the spend ceiling, a condition beside the run as it is for the unjudged kind. The judge is not
#: here — it is the one seat the judged kind fills.
JUDGED_CALLABLE_UNSEATED: frozenset[str] = frozenset(
    {
        *(name for role in SHARED_CORE.roles if role.name != "judge" for name in (role.name, *role.pins)),
        "max_cost_usd",
    }
)

#: The judge pins a judged callable kind's contract must seat, by role or one by one.
_JUDGE_SEATS = next(role for role in SHARED_CORE.roles if role.name == "judge")


#: The refusal of a runner nothing names: it has no ``__name__`` and no arm's name was given for it.
NO_NAME_FOR_THE_ARM = "{runner!r} has no __name__ to label its arm by; name the arm ({{'<name>': runner}})"


def _launch_settings(
    arms: int = 1, max_cost_usd: float | None = None, cell_timeout_s: float | None = None
) -> LaunchSettings:
    """The launch settings of the one-call path, for a launch of ``arms`` arms, capped at ``max_cost_usd`` a run.

    Every arm of the launch admitted and started together (:class:`~threetears.evals.quick.contract.Eval` launches one,
    a comparison one per arm). With no cap, ceiling enforcement is off and every run
    records that it ran uncapped (``max_cost_usd_origin == "uncapped"``), which its summary says: the candidate
    is an opaque callable whose spend the engine sees only after the fact, and only when it reports it (an
    :class:`~threetears.evals.quick.answer.Answer`), so no ceiling is imposed that nobody asked for. With one,
    enforcement is on and each run's own cost cap (:class:`~threetears.evals.run.EvalRunCostCap`) counts every
    result's reported spend — the candidate's and the judge's — and stops the run ``budget_stopped`` between
    cells once it is over, or at the first result whose spend went unpriced. The cap is also the configured
    ceiling, so the launch, which names it (:func:`~threetears.evals.run.start_run`'s ``max_cost_usd``), may
    not exceed it, and the run records it as ``chosen``. The out-of-run ceiling binds nothing, since the
    callable kind declines ``n_variations`` and so never generates; no metered tools are declared
    (``max_metered_calls=None``). A judge scores one dimension at a time.

    A launch naming a cell's time limit is its own ceiling on it, as its cap is: with none declared a launch may only
    lower the engine's default, and a limit is named to raise it.
    """
    return LaunchSettings(
        max_launch_arms=arms,
        max_admitted_runs=arms,
        judge_concurrency=1,
        enforcement_enabled=max_cost_usd is not None,
        max_cost_usd=1.0 if max_cost_usd is None else max_cost_usd,
        max_metered_calls=None,
        max_cell_timeout_s=cell_timeout_s,
        max_out_of_run_cost_usd=1.0 if max_cost_usd is None else max_cost_usd,
    )


def refuse_an_unusable_cap(max_cost_usd: float | None) -> None:
    """Refuse a spend ceiling that is not a positive finite number of US dollars.

    :raises ValueError: A ``max_cost_usd`` that is a bool, not a number, not finite, or not above 0.
    """
    if max_cost_usd is not None and (
        isinstance(max_cost_usd, bool)
        or not isinstance(max_cost_usd, int | float)
        or not math.isfinite(max_cost_usd)
        or max_cost_usd <= 0
    ):
        raise ValueError(f"max_cost_usd= is a spend ceiling in US dollars: a positive number, not {max_cost_usd!r}")


def refuse_an_unusable_time_limit(cell_timeout_s: float | None) -> None:
    """Refuse a cell's time limit that is not a positive finite number of seconds.

    :raises ValueError: A ``cell_timeout_s`` that is a bool, not a number, not finite, or not above 0.
    """
    if cell_timeout_s is not None and (
        isinstance(cell_timeout_s, bool)
        or not isinstance(cell_timeout_s, int | float)
        or not math.isfinite(cell_timeout_s)
        or cell_timeout_s <= 0
    ):
        raise ValueError(
            f"cell_timeout_s= is the most one cell may take, in seconds: a positive number, not {cell_timeout_s!r}"
        )


def _scorer_reader_name(name: str) -> str:
    """What a reader calls a scorer's measure: its def's name in words, as a score — ``exact_match`` is "Exact match
    score".

    :param name: The scorer's ``__name__``.
    :return: The reader-facing name its descriptor carries.
    """
    words = " ".join(name.replace("_", " ").split())
    return f"{words[:1].upper()}{words[1:]} score"


def scorer_measure(
    scorer: Scorer,
    *,
    margin: float | None = None,
    value_range: tuple[float, float] | None = None,
    guardrail: Guardrail | None = None,
) -> MetricDescriptor:
    """The measure one scorer function reports: a quality score, higher is better, over scored results.

    A scorer its author declares a check (:func:`~threetears.evals.quick.graders.declares_a_check`: annotated
    ``-> bool``, or declaring no number) is a
    pass/fail — ``pass_fail``, whose 0 fails the trial it is on — and is declared on the range 0 to 1, margin or not:
    its intervals stay inside what a pass rate can be, and with a margin its equivalence test is the bounded one that
    holds its error rate at any n. A scorer declared to grade a number (annotated ``-> float`` or ``-> int``, or given
    a range) is on the range its caller declares (``grader(range=...)``), or on none, since nothing else says what its
    values can be: its intervals are then the unclipped t intervals, and it takes no margin
    (:func:`refuse_unusable_margins`).

    Declared a guardrail (``guardrail=``), it is instead a measure no arm may get worse on: on no merit axis, so it
    joins no contrast and no composite, with the guardrail's direction and its margin as the measure's
    ``materiality_threshold``.

    :param scorer: The scorer. Its ``__name__`` names the measure and the first line of its docstring,
        when it has one, describes it.
    :param margin: The measure's declared margin (``materiality_threshold``): the most a difference in it may be and
        still be too small to act on, so a contrast on it can read ``equivalent``. ``None`` declares none,
        and no contrast on it can.
    :param value_range: The lowest and highest value a scorer grading a number can return, or ``None``; given, it
        declares the scorer grades a number, unless its return is annotated ``-> bool``.
    :param guardrail: Declares the measure a guardrail, with its margin and direction; ``None`` for a quality score.
        A guardrail takes no ``margin`` beside it: its margin is the guardrail's own.
    :return: The descriptor :func:`callable_host` registers for it.
    :raises ValueError: Both ``margin`` and ``guardrail`` are given, or its return annotation is read as both kinds or
        neither (:func:`~threetears.evals.quick.graders.declares_a_check`).
    """
    name = _scorer_name(scorer)
    doc = inspect.getdoc(scorer)
    check = declares_a_check(scorer, ranged=value_range is not None)
    if guardrail is not None:
        if margin is not None:
            raise ValueError(_MARGIN_ON_A_GUARDRAIL.format(name=name))
        return MetricDescriptor(
            name=name,
            reader_name=_scorer_reader_name(name),
            data_type="numeric",
            family="mechanical",
            transferability_class="mechanical",
            attribution_scope="end_to_end",
            description=doc.splitlines()[0] if doc else f"The score the {name} function gave the candidate's answer.",
            higher_is_better=guardrail.higher_is_better,
            guardrail=True,
            population="scored",
            materiality_threshold=guardrail.margin,
            value_range=(0.0, 1.0) if check else value_range,
            pass_fail=check,
        )
    return MetricDescriptor(
        name=name,
        # The def's own name in words, marked a score so it never heads a column alike with an engine measure.
        reader_name=_scorer_reader_name(name),
        data_type="numeric",
        family="mechanical",
        transferability_class="mechanical",
        attribution_scope="end_to_end",
        description=doc.splitlines()[0] if doc else f"The score the {name} function gave the candidate's answer.",
        higher_is_better=True,
        merit_axis="quality",
        population="scored",
        materiality_threshold=margin,
        value_range=(0.0, 1.0) if check else value_range,
        pass_fail=check,
    )


def _as_range(bounds: tuple[float, float] | None) -> tuple[float, float] | None:
    """A declared range as two floats, or None when none is declared."""
    return None if bounds is None else (float(bounds[0]), float(bounds[1]))


class _GraderContradictsItsDeclaration(CandidateKindDefect):
    """A function grader returned a value its declared kind cannot hold
    (:func:`~threetears.evals.quick.graders.declares_a_check`): anything but True, False, 0 or 1 from a check (a
    number, ``None``, a numpy bool), or a bool from a grader declared to grade a number.

    The grader is the eval's own code, the rig, and the measure it lands under says something its value contradicts.
    Excluding the cell would drop a verdict the grader gave and shrink the count every reading states over the rest,
    so, as for a kind contradicting its declaration, the run fails at the first such answer, naming the declaration to
    write. The cell is recorded with what it spent.
    """

    def __init__(self, message: str, *, kind: str, declared: JudgedArtifact, has_evidence: bool) -> None:
        """Say what the grader returned and the declaration that fixes it.

        :param message: What it returned, how it is declared, and what to write.
        :param kind: The kind whose grader it is.
        :param declared: The kind's ``judged_artifact``.
        :param has_evidence: Whether the cell carried judge evidence.
        """
        super().__init__(kind, declared=declared, has_evidence=has_evidence)
        self.args = (message,)


class _DocumentsUndeclared(CandidateKindDefect):
    """A runner's answer declared no documents, and its eval's ``Claims`` reads the candidate's own
    (``grounded_in="run"``).

    The runner is the eval's own wiring, so every answer would do it: a grounded share over answers that said nothing
    of what they read would read as a candidate that read nothing. So the run fails at the first such answer, naming
    the fix, rather than every cell reading a grounded share of nothing.
    """

    def __init__(self, message: str, *, kind: str, declared: JudgedArtifact, has_evidence: bool) -> None:
        """Say what the answer lacked and how to declare it.

        :param message: What it lacked, and what to return.
        :param kind: The kind whose runner it is.
        :param declared: The kind's ``judged_artifact``.
        :param has_evidence: Whether the cell carried judge evidence.
        """
        super().__init__(kind, declared=declared, has_evidence=has_evidence)
        self.args = (message,)


def refuse_unusable_margins(
    scorers: Sequence[Scorer],
    margins: Mapping[str, float],
    ranges: Mapping[str, tuple[float, float]] | None = None,
) -> None:
    """Refuse a margin or a range no scorer's measure could carry, naming what can carry one.

    A margin is what lets a contrast read ``equivalent``, and the equivalence test needs the measure's range
    (#695). A check (:func:`~threetears.evals.quick.graders.declares_a_check`) is on 0 to 1; a scorer declared to grade a number has the range ``ranges``
    declares for it, or none, and a margin on it with none is refused here rather than accepted and never tested.

    :param scorers: The scorers whose measures the margins are declared on.
    :param margins: Each margin, by the name of the scorer it is declared on.
    :param ranges: Each range declared on a scorer, by its name: it declares the scorer grades a number.
    :raises ValueError: A margin or range on a name no scorer has (the classifier's accuracy and every engine core
        measure among them), a margin that is not a positive finite number, a range on a scorer annotated
        ``-> bool`` or one that is not two finite numbers, low below high, or a margin on a scorer annotated to
        return a number with no range.
    """
    ranges = dict(ranges or {})
    names = [_scorer_name(scorer) for scorer in scorers]
    by_name = dict(zip(names, scorers, strict=True))
    for name, bounds in ranges.items():
        if name not in names:
            raise ValueError(
                f"a range names {name!r}, which no grader reports; a range is declared on a grader "
                f"(grader(<function>, range=(1, 5))): {', '.join(map(repr, names)) or 'none were given'}"
            )
        if declares_a_check(by_name[name], ranged=True):
            raise ValueError(
                f"{name!r} returns a bool, a pass/fail, which is on 0 to 1 already: declare range= only on a "
                "grader returning a number"
            )
        if (
            not isinstance(bounds, tuple | list)
            or len(bounds) != 2
            or any(
                isinstance(end, bool) or not isinstance(end, int | float) or not math.isfinite(end) for end in bounds
            )
            or not bounds[0] < bounds[1]
        ):
            raise ValueError(
                f"the range of {name!r} is the lowest and the highest score it can return, as two numbers, low "
                f"first: grader({name}, range=(1, 5)) for a 1-to-5 score, not {bounds!r}"
            )
    for name, margin in margins.items():
        if name in _CLASSIFIER_NAMES or name in METRIC_DESCRIPTORS:
            raise ValueError(
                f"a margin on {name!r} is not a scorer's: it is an engine core measure, whose descriptor the engine "
                "owns. A margin on a core rate measure (accuracy) is declared on the runs instead: "
                "grader('label', margin=0.05) on the first field grader declares it on every arm's run"
            )
        if name not in names:
            raise ValueError(
                f"a margin names {name!r}, which no grader reports; a margin is declared on a grader "
                f"(grader(<function>, margin=0.05)): {', '.join(map(repr, names)) or 'none were given'}"
            )
        if isinstance(margin, bool) or not isinstance(margin, int | float) or not math.isfinite(margin) or margin <= 0:
            raise ValueError(
                f"the margin on {name!r} is a positive number in the measure's own units (0.05 is five points on a "
                f"pass rate), not {margin!r}"
            )
        if name not in ranges and not declares_a_check(by_name[name]):
            raise ValueError(
                f"a margin on {name!r} needs its range too: {name!r} is annotated to return a number, so nothing "
                "says what its scores can be, and with no range no test can show two arms inside a margin (one rare "
                f"large score can hide a move). Declare the lowest and highest score it can return beside the margin: "
                f"grader({name}, margin=..., range=(1, 5)) for a 1-to-5 score. A pass/fail grader (annotated -> bool, "
                "or not annotated) needs none"
            )


#: Why a scorer named in both ``margins=`` and ``guardrails=`` is refused, naming it.
_MARGIN_ON_A_GUARDRAIL = (
    "{name!r} is declared a guardrail and given a margin too: a guardrail is never contrasted, so a margin for "
    "equivalence has no use on it, and its own margin is its guard (grader(..., guard=0.02)); drop the margin"
)


def refuse_unusable_guardrails(
    scorers: Sequence[Scorer],
    guardrails: Mapping[str, Guardrail],
    *,
    margins: Mapping[str, float] | None = None,
    ranges: Mapping[str, tuple[float, float]] | None = None,
) -> None:
    """Refuse a guardrail no grader's measure could carry, naming the ones that can.

    A judged dimension's guardrail is the :class:`~threetears.evals.quick.judged.Judge`'s to declare and refuse
    (``Judge(guard=...)``); this holds a function grader's.

    :param scorers: The graders whose measures a guardrail may be declared on.
    :param guardrails: Each guardrail, by the name of the grader it is declared on.
    :param margins: The margins declared beside them, by grader.
    :param ranges: The ranges declared for graders returning a number, by grader.
    :raises ValueError: A guardrail that is not a :class:`~threetears.evals.quick.guardrails.Guardrail`; on an engine
        core measure, or a name no grader has; on a grader also given a margin; or a margin as wide as the grader's
        range (0 to 1 for a pass/fail).
    """
    names = [_scorer_name(scorer) for scorer in scorers]
    by_name = dict(zip(names, scorers, strict=True))
    for name, guardrail in guardrails.items():
        if not isinstance(guardrail, Guardrail):
            raise ValueError(f"a guard is declared as grader(<function>, guard=0.02), not {guardrail!r}")
        if name in _CLASSIFIER_NAMES or name in METRIC_DESCRIPTORS:
            raise ValueError(
                f"a guardrail on {name!r} cannot be declared: it is an engine core measure, read under the core's own "
                "description. Grade what the runner must not get worse on with a function "
                "(def no_leak(case, out) -> bool: ...) and guard that: grader(no_leak, guard=0.02)"
            )
        if name not in by_name:
            raise ValueError(
                f"a guard names {name!r}, which no grader reports; a guard is declared on a grader "
                f"(grader(<function>, guard=0.02)): {', '.join(map(repr, names)) or 'none were given'}"
            )
        if margins and name in margins:
            raise ValueError(_MARGIN_ON_A_GUARDRAIL.format(name=name))
        bounds = (
            (0.0, 1.0) if declares_a_check(by_name[name], ranged=name in (ranges or {})) else (ranges or {}).get(name)
        )
        if bounds is not None and guardrail.margin >= bounds[1] - bounds[0]:
            forms = PageForms.off_page()
            low, high = (forms.echoed(end, measure=name).text for end in bounds)
            raise ValueError(
                f"a margin of {guardrail.margin!r} on {name!r}, which scores {low} to {high}, is "
                "as wide as every value it can return, so every arm would hold whatever it did; declare a "
                "smaller one"
            )


def callable_kind_contracts(levers: Sequence[str] = ()) -> tuple[KindContract, KindContract]:
    """The contracts of both callable kinds, declaring ``levers`` as each run's levels beside its model.

    With no levers, :data:`CALLABLE_KIND_CONTRACT` and :data:`JUDGED_CALLABLE_KIND_CONTRACT` themselves, so a
    host declaring none keys its runs exactly as before. With levers, the same seats and an overlay model
    (:func:`~threetears.evals.quick.levers.levers_model`) whose every field is a lever the engine names
    ``callable.<name>`` (``callable-judged.<name>`` on a judged run), resolves into each run's variant key and
    accepts as a campaign's axis. A host of the caller's own declares these on its profile's ``kinds`` to
    take an arm's levers.

    :param levers: The levers' names.
    :return: The unjudged kind's contract, then the judged kind's.
    :raises ValueError: A lever name no overlay field could carry, ``model``, or one given twice.
    """
    if not levers:
        return CALLABLE_KIND_CONTRACT, JUDGED_CALLABLE_KIND_CONTRACT
    overlays = levers_model(levers)
    return (
        KindContract(CALLABLE_KIND, overlays=overlays, seats=CALLABLE_KIND_CONTRACT.seats),
        KindContract(JUDGED_CALLABLE_KIND, overlays=overlays, seats=JUDGED_CALLABLE_KIND_CONTRACT.seats),
    )


def _arm_payload(arm: str | None, ran: Mapping[str, Any]) -> dict[str, Any]:
    """The ``host_payload`` an arm's run carries, under this module's own keys: its name where it has one, and what it
    ran and what graded it (:mod:`threetears.evals.quick.ran`), which a continuation is held to."""
    carried = ran_payload(ran)
    if arm is None:
        return carried
    return {_ARM_PAYLOAD_KEY: arm, **carried}


def _arm_of_run(run: EvalRun) -> str:
    """The arm a run is, by name: what its launch stated, else its candidate model's label."""
    named = (run.host_payload or {}).get(_ARM_PAYLOAD_KEY)
    return named if isinstance(named, str) and named else run.candidate_model


def launched_as_run(run: EvalRun) -> tuple[str | None, str, str]:
    """How a stored run's arm was launched, as a continued comparison compares it
    (:func:`~threetears.evals.quick.continuation.launched_as`): the arm's name its launch stated on the run's payload
    under this module's key (``None`` for an arm named by its model), its candidate model and its levers."""
    named = (run.host_payload or {}).get(_ARM_PAYLOAD_KEY)
    return launched_as(named if isinstance(named, str) and named else None, run.candidate_model, run.overlays)


def _arm_levels(run: EvalRun) -> dict[str, SweepableValue]:
    """A run's level of :data:`ARM_LEVER`, the host's one lever of its own, keyed into its variant."""
    arm = _arm_of_run(run)
    return {ARM_LEVER: SweepableValue.of(arm, display=arm, scale=NominalScale())}


#: The arm lever as ``callable_host(arms=True)`` declares it.
_ARM_SWEEPABLE = Sweepable(
    name=ARM_LEVER,
    role="lever",
    read=lambda run, _results: _arm_of_run(run),
    reader_prose="the arm of a comparison the run is, by the name the comparison gave it",
    reader_name="candidate",
    # Which candidate the run is, not a setting it ran at: the arm moves nothing off its own footing.
    departs_production=lambda _run, _results: False,
)


def callable_host(
    scorers: Sequence[Scorer] = (),
    *,
    levers: Sequence[str] = (),
    world: World | None = None,
    arms: bool = False,
    margins: Mapping[str, float] | None = None,
    ranges: Mapping[str, tuple[float, float]] | None = None,
    store: DocumentStore | None = None,
    clients: CompletionClients | None = None,
    trace_sink: TraceSink | None = None,
    guardrails: Mapping[str, Guardrail] | None = None,
    derived: Sequence[MetricDescriptor] = (),
    claim_readers: Mapping[str, ClaimReader] | None = None,
    claim_cuts: Iterable[str] = (),
) -> EvalHost:
    """The least host there is: the shared core, one measure per scorer, no world, an in-memory store.

    What :class:`~threetears.evals.quick.contract.Eval` builds when it is handed no host. With no ``store``, its store
    lives as long as the returned value, so a caller wanting to run several candidates into one store and compare them
    builds this once and hands it to each call. With one, the runs are wherever that store keeps them, and a later
    process reads them through ``callable_host(<the same scorers>, store=<the same store>)``. A classifier's ``match``
    and ``confusion_cell`` are core measures, so a host for a classifier with no scorers of its own declares none:
    ``callable_host()``. It declares the contracts of both callable kinds, so one host serves judged and unjudged calls
    alike.

    :param scorers: The scorer functions whose measures the host declares.
    :param levers: The levers every run in this host states a level of beside its model
        (:func:`callable_kind_contracts`), each handed to :class:`~threetears.evals.quick.contract.Eval` as ``levers=``.
    :param world: The world a world run seeds (:class:`~threetears.evals.quick.world.World`), declared on the
        profile; ``None`` declares none.
    :param arms: Declare :data:`ARM_LEVER`, the lever a comparison (an eval whose runner is a mapping of arms)
        names its arms on, so its report reads ``candidate=<name>``; what a comparison builds when handed no
        host. A run that states no arm (an eval of one arm in this host) is at its candidate model's label.
    :param margins: A margin declared on a scorer's measure, by the scorer's name (:func:`scorer_measure`), so a
        contrast on it can read ``equivalent``; ``None`` declares none. No margin is ever assumed.
    :param ranges: The lowest and highest score a scorer returning a number can give, by the scorer's name
        (``{"rating": (1, 5)}``), which declares that it grades a number: its intervals stay inside it, and a margin on
        it can be tested. A check is on 0 to 1 already (:func:`~threetears.evals.quick.graders.declares_a_check`). A
        score outside its range fails the run, naming the scorer and the case.
    :param store: Where every document is stored (any :class:`~threetears.evals.schema.DocumentStore`):
        :class:`~threetears.evals.storage.SqliteDocumentStore` keeps the runs in a file. ``None`` builds a fresh
        :class:`~threetears.evals.storage.InMemoryDocumentStore`, which keeps nothing past the process.
    :param clients: The completion clients the engine's own model calls use after the run (a re-judge, an
        analysis), as :class:`~threetears.evals.kernel.host.EvalHost` takes them; ``None`` supplies none,
        and a call needing them is refused. A :class:`~threetears.evals.quick.Judge` brings its own for the run.
    :param trace_sink: Where each cell's trace is sent, as :class:`~threetears.evals.kernel.host.EvalHost` takes
        it; ``None`` traces nothing.
    :param guardrails: The scorers declared guardrails, by name, each with its margin and direction
        (:class:`~threetears.evals.quick.Guardrail`): measures no arm may get worse on, decided apart from
        every contrast. A guardrail on a judged dimension is the campaign's to declare, so it is
        :class:`~threetears.evals.quick.judged.Judge`'s, not a host's. ``None`` declares none.
    :param derived: The readings of claims the host derives (``MetricDescriptor.derived_from``), as a
        :class:`~threetears.evals.quick.claims.Claims` declares them (``Claims.derived``); none by default.
    :param claim_readers: The claim reader for each criterion ``derived`` reads from, by criterion name
        (``Claims.read``); ``None`` registers none.
    :param claim_cuts: PROVISIONAL. The cuts its claim graders cut each answer under today (``Claims.segmentation``),
        declared current (``HostProfile.claim_cuts``); none by default.
    :return: The host.
    :raises ValueError: A scorer has no usable name, two share one, or one takes a classifier measure's name or
        any other engine core measure's; a lever name is unusable or repeated; a margin names no scorer,
        is not a positive number or is on a scorer with no range; a range is unusable
        (:func:`refuse_unusable_margins`); or a guardrail names no scorer, is not a ``Guardrail``, is declared
        on a scorer given a margin too, or is as wide as its scorer's range.
    """
    _refuse_unnamed_or_repeated(scorers)
    margins = dict(margins or {})
    ranges = dict(ranges or {})
    if declared_twice := sorted(
        scorer.descriptor.name
        for scorer in scorers
        if isinstance(scorer, Measure) and scorer.descriptor.name in {*margins, *ranges, *(guardrails or {})}
    ):
        raise ValueError(
            f"{', '.join(declared_twice)} declare(s) its margin, range and guardrail on its own @measure; "
            "declare them there rather than in margins=, ranges= or guardrails="
        )
    refuse_unusable_margins(scorers, margins, ranges)
    guardrails = dict(guardrails or {})
    refuse_unusable_guardrails(scorers, guardrails, margins=margins, ranges=ranges)
    return EvalHost(
        profile=HostProfile(
            host_id=CALLABLE_HOST_ID,
            host_sweepables=SweepableRegistry((*CORE_SWEEPABLES, _ARM_SWEEPABLE), roles=CORE_ROLES)
            if arms
            else SHARED_CORE,
            measures=MeasureRegistry(
                [
                    # A Measure declares itself; any other scorer is declared here, with what this call declares on it.
                    *(
                        scorer.descriptor
                        if isinstance(scorer, Measure)
                        else scorer_measure(
                            scorer,
                            margin=margins.get(_scorer_name(scorer)),
                            value_range=_as_range(ranges.get(_scorer_name(scorer))),
                            guardrail=guardrails.get(_scorer_name(scorer)),
                        )
                        for scorer in scorers
                    ),
                    *derived,
                ]
            ),
            kinds=callable_kind_contracts(levers),
            world=None if world is None else world.registry,
            # The world's tools described from their own schemas, so the goal-check gate closes a parameter the
            # way the agent's calls are held to: an enum-closed one may be compared, a free string may not.
            action_parameters=None if world is None or not world.stateful else world.action_parameters,
            tool_actions=None if world is None or not world.stateful else world.tool_actions,
            variant_levers=_arm_levels if arms else None,
            claim_readers=dict(claim_readers or {}),
            claim_cuts=frozenset(claim_cuts),
        ),
        storage=EvalStorage(InMemoryDocumentStore() if store is None else store),
        # A quick run's model calls go through the package's own client, whose errors this reads: a judge's call the
        # account was refused stops the run, and one the provider declined excludes its cell.
        failure_describer=_describe_failure(),
        trace_sink=trace_sink,
        blocking_executor=None,
        cell_timeout=default_cell_timeout,
        clients=clients,
    )


def _describe_failure() -> ProviderFailureDescriber:
    """The package client's describer, imported when a host is built: the client loads only when a run needs it."""
    from threetears.evals.providers import describe_failure

    return describe_failure


def _owner_of(raised: BaseException) -> FailureOwner:
    """Whose failure a candidate's raise was: the owner a :class:`~threetears.evals.providers.ProviderError` names,
    else the candidate's — any other exception is the caller's code, or a client this package cannot read."""
    from threetears.evals.providers import ProviderError

    return raised.owner if isinstance(raised, ProviderError) else "candidate"


def callable_kind(
    candidate: Candidate | ToolUsingCandidate,
    scorers: Sequence[Scorer] = (),
    *,
    classifies: bool = False,
    label_field: str | None = None,
    judge: Judge | None = None,
    tools: Mapping[str, Tool] | None = None,
    ranges: Mapping[str, tuple[float, float]] | None = None,
    claims: Claims | None = None,
) -> CandidateKind:
    """The kind over a plain async candidate and its scorers, for a host of your own to launch.

    What :class:`~threetears.evals.quick.contract.Eval` runs each cell through, as an ordinary
    :class:`~threetears.evals.kernel.CandidateKind` a launcher wires like any other (``KindWiring(kind_factory=lambda
    _cell: kind, ...)``), declared on the profile under :data:`CALLABLE_KIND` by :func:`callable_kind_contracts`
    (:data:`JUDGED_CALLABLE_KIND` with a judge). Each cell calls the candidate with its case, read from the stored test
    case's ``host_payload["case"]``, where the quick path stores it, and each scorer with the case and the answer,
    landing each score as a host measure under the scorer's name. A candidate that raises fails its cell; a scorer that
    raises excludes it; one returning a value its declaration cannot hold
    (:func:`~threetears.evals.quick.graders.declares_a_check`: no finite number, one outside its range, or anything but
    a bool from a check) fails the run, naming the case by its ``name``, else by its stored id.

    :param candidate: The callable under test.
    :param scorers: The grades: plain functions, or :class:`~threetears.evals.quick.Measure` objects declaring their own
        measure (``@measure(...)``), each reported under its name.
    :param classifies: Whether each case carries an expected label (``host_payload["expected"]``), landing ``match``
        and ``confusion_cell``.
    :param label_field: The field of the answer its label is read from; ``None`` reads the answer itself.
    :param judge: The judge whose evidence each answer carries, for the judged kind; ``None`` for an unjudged one.
    :param tools: The tools the candidate is called with beside each case; ``None`` for a candidate called alone.
    :param ranges: Each scorer's range, by name, every score is held to; a ``Measure``'s own ``value_range`` when not
        named here.
    :param claims: The claims grader whose evidence each answer carries, for a template declaring its criterion
        (graded by the run's judge, under :data:`JUDGED_CALLABLE_KIND`); ``None`` for none.
    :return: The kind: one instance serves every cell of a run.
    """
    _refuse_unnamed_or_repeated(scorers)
    held = {
        scorer.descriptor.name: scorer.descriptor.value_range
        for scorer in scorers
        if isinstance(scorer, Measure) and scorer.descriptor.value_range is not None
    }
    return CallableKind(
        candidate,
        scorers,
        classifies=classifies,
        label_field=label_field,
        judge=judge,
        tools=tools,
        ranges={**held, **(ranges or {})},
        claims=claims,
    )


#: The one role a callable candidate's own spend lands under — what its answer's cost is summed over.
_CANDIDATE_ROLE: tuple[KnownUsageRole, ...] = ("candidate",)


@dataclass(frozen=True)
class _Prepared:
    """One cell's candidate, as ``prepare`` hands it to ``invoke``."""

    model: str
    tools: CellTools | None = None


class CallableKind:
    """The candidate-kind seam over a plain callable and its scorer functions.

    ``invoke`` calls the candidate with the case it was given and each scorer with that case and the
    answer, and reports the scores as host measures, and an :class:`~threetears.evals.quick.answer.Answer`'s
    spend as the cell's ``candidate`` usage. A candidate that raises FAILS its cell (a
    candidate error lowers the score; a broken candidate must not vanish); a scorer that raises, or a
    :class:`~threetears.evals.quick.Measure` returning something that is not a number, EXCLUDES it, because the grader
    is the rig rather than the thing under test. A function grader's value its declaration cannot hold
    (:func:`~threetears.evals.quick.graders.declares_a_check`: anything but True, False, 0 or 1 from a check, ``None``
    and a numpy bool among them; from a grader of a number, a bool, anything that is no finite number, or a score
    outside the range declared for it) FAILS THE RUN at the first such answer, naming the case and the fix: dropping
    the cell would drop a verdict the grader gave and shrink the count, or the mean, every reading states. A classifying kind also lands ``match`` and ``confusion_cell`` against the
    expected label its case carries, the answer counted as :data:`UNUSABLE_ANSWER` when it is no label.
    A judged kind is a document kind: every answer carries the evidence its judge reads
    (:func:`~threetears.evals.quick.judged.judge_evidence`), and the engine's judge scores it after ``invoke``.
    A kind with a claims grader renders each answer's claim evidence
    (:meth:`~threetears.evals.quick.claims.Claims.evidence`) whatever it declares a judge reads, and the run's judge
    grades its claims after the rubric; an answer that cannot be cut excludes its cell, and one declaring no
    documents to a grader reading the candidate's own fails the run.
    A kind with tools hands the candidate each cell's own :class:`~threetears.evals.quick.tools.CellTools`,
    wired to the cell's cassettes when it is handed any; a rig fault a tool call met excludes the cell even
    when the candidate caught it.
    """

    judged_artifact = JudgedArtifact.UNJUDGED
    #: No limit of the kind's own: it holds nothing between cells (each cell's tools are its own
    #: :class:`~threetears.evals.quick.tools.CellTools`), and whether the callable is safe beside itself is its
    #: author's to say — which :class:`~threetears.evals.quick.contract.Eval` asks through ``measure_latency``, its cases
    #: running several at once unless latency is under test.
    max_concurrent_cells: int | None = None

    def __init__(
        self,
        candidate: Candidate | ToolUsingCandidate,
        scorers: Sequence[Scorer],
        *,
        classifies: bool = False,
        label_field: str | None = None,
        judge: Judge | None = None,
        tools: Mapping[str, Tool] | None = None,
        recording: ToolRecording | None = None,
        ranges: Mapping[str, tuple[float, float]] | None = None,
        positions: Mapping[str, int] | None = None,
        claims: Claims | None = None,
        fields: Sequence[str] = (),
    ) -> None:
        """Bind the candidate and its scorers.

        :param candidate: The callable under test.
        :param scorers: The grades, each reported under its own name.
        :param classifies: Whether the candidate is a classifier, whose every case carries its expected label.
        :param label_field: The field of the answer its label is read from; ``None`` reads the answer itself, which is
            a label only as a non-blank string.
        :param judge: The judge whose evidence each answer carries, or ``None`` for an unjudged kind.
        :param tools: The tools the candidate is called with beside each case, or ``None`` for a candidate
            called with the case alone. A candidate handed tools answers a
            :class:`~threetears.evals.quick.world.WorldOutcome`: its answer, and the calls it made.
        :param recording: Where the tools' answers are recorded or replayed from, or ``None`` to call them live.
        :param ranges: Each scorer's declared range, by its name, which every score it returns must lie in.
        :param positions: Each case's index in the case list its runs store (``EvalRun.test_case_ids``), by its stored
            id, which an error line names a case given no ``id`` by (:func:`_case_called`): the quick path passes the
            cases it stores, in their order. ``None`` (a host's own kind, :func:`callable_kind`) names such a case by
            its stored id.
        :param claims: The claims grader whose evidence each answer carries, or ``None``.
        :param fields: The fields the graders read off each answer, by name: whether the answer carried each is recorded
            on its result (:data:`_FIELDS_PRESENT_KEY`). None for graders that read no field.
        """
        self._candidate = candidate
        self._fields = tuple(fields)
        self._claims = claims
        self._positions = dict(positions or {})
        self._ranges = dict(ranges or {})
        self._tools = dict(tools) if tools is not None else None
        self._scorers = tuple(scorers)
        # What each function grader declares it grades, which every value it returns is held to (a Measure declares
        # itself): the checks, each by how it declares it (annotated -> bool, or declaring nothing), and the numbers.
        functions = {_scorer_name(scorer): scorer for scorer in self._scorers if not isinstance(scorer, Measure)}
        self._checks = {
            name: "annotated -> bool" if declares_a_check(scorer, ranged=True) else "not annotated and given no range"
            for name, scorer in functions.items()
            if declares_a_check(scorer, ranged=name in self._ranges)
        }
        self._numbers = frozenset(functions) - set(self._checks)
        self._classifies = classifies
        self._label_field = label_field
        self._recording = recording
        self._judge = judge
        self.judged_artifact = JudgedArtifact.UNJUDGED if judge is None else JudgedArtifact.DOCUMENT

    @property
    def calls_tools(self) -> bool:
        """Whether the candidate declares tools, which is what lets a run of this kind record or replay."""
        return self._tools is not None

    async def prepare(
        self,
        *,
        subject_snapshot: SubjectSnapshot | None,
        variant_config: VariantConfig,
        world_seed: WorldSeed,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: WorldSession | None,
    ) -> _Prepared:
        """Records the arm's model label, and builds the cell's tools, wired to its cassettes when it has any.

        :param subject_snapshot: The run's subject, unused.
        :param variant_config: The cell's variant; its candidate model labels the arm.
        :param world_seed: The template's seed, which this kind has no world to write.
        :param span_window: The cell's trace windows, unused.
        :param cassettes: The cell's cassettes in a capture or replay run, which only a kind with tools is
            launched with, and ``None`` with cassettes off.
        :param world: Unread — a callable has no world to seed, so the cell opens none.
        :return: The prepared candidate.
        """
        tools = CellTools(self._tools, recording=self._recording) if self._tools is not None else None
        if cassettes is not None and tools is not None:
            cassettes.wire(tools)
        return _Prepared(model=variant_config.candidate_model, tools=tools)

    async def invoke(self, instance: _Prepared, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        """Run the candidate on one case, grade its answer, and report the grades.

        :param instance: What ``prepare`` returned.
        :param test_case: The cell's case; the caller's case rides on its ``host_payload``.
        :param sink: The cell's sink. What an :class:`~threetears.evals.quick.answer.Answer` reports it cost is
            counted the moment it returns; the run's cost cap is read between cells, so the call is never refused.
        :return: The answer as the stored trace, and each scorer's grade as a host measure, beside a
            classifier's ``match`` and ``confusion_cell``, and a judged kind's evidence.
        """
        case = test_case.host_payload[_CASE_KEY]
        if instance.tools is not None:
            instance.tools.bind_case(case)
        try:
            # Every Model call the runner makes is added to this call's own ledger, and lands as its spend.
            with cell_spend() as ledger:
                returned = await _call_candidate(self._candidate, case, instance.tools)
                answer, telemetry = unwrap_answer(returned)
            telemetry = spent(ledger, telemetry)
            # What the candidate read, beside its answer and never in it: no grader or judge reads it as the answer.
            read = returned.documents if isinstance(returned, Answer) else None
        except ApparatusError:
            # The rig's fault under the candidate (a replay miss fails the run) is the engine's to record, from what
            # the cell reports here: what the runner's calls were billed before the fault is still the cell's spend,
            # since a call sent and then refused by its recording was paid for.
            if billed := ledger.rows():
                paid = CandidateTelemetry(turns_delivered=0, usage=billed)
                sink.report_progress(lambda: CandidateOutput(telemetry=paid))
            raise
        # prawduct:ok-broad-except — the candidate is the caller's code under test: whatever it raises is its failure, recorded on the cell, unless the provider's answer says the account was refused or the provider declined the call
        except Exception as raised:
            owner = _owner_of(raised)
            if owner != "candidate":
                # A call the package's client made that the provider refused, declined, or answered for a model it
                # does not serve says nothing about the candidate: the cell is excluded, never judged. The account's
                # refusal also stops the run, since every later call meets it, and a model not served stops it once
                # its cells keep meeting that.
                said = {
                    "account": "was refused for the calling account",
                    "provider": "was declined by the provider",
                    "unserved": "named a model the provider does not serve",
                }[owner]
                excluded = f"apparatus: the candidate's provider call {said}: {raised}"
                contain(raised, log=log, what=excluded)
                return CandidateOutput(
                    infra_errors=[excluded],
                    account_refused=owner == "account",
                    model_unserved=owner == "unserved",
                    telemetry=CandidateTelemetry(turns_delivered=0),
                )
            said = _raised_words("the candidate", raised, test_case)
            contain(raised, log=log, what=said)
            missed = _missed(test_case.host_payload[_EXPECTED_KEY]) if self._classifies else {}
            return CandidateOutput(
                candidate_errors=[said],
                # A programming error is the runner's own code failing while it handles the reply, which no model call
                # raises: still the candidate's failure, named as its code's, with its handling of the reply to check.
                code_raised=isinstance(raised, PROGRAMMING_ERRORS),
                host_measures=missed,
                # One call, and it answered nothing: a refusal's round trip is no turn's time or spend.
                telemetry=CandidateTelemetry(turns_delivered=0),
            )
        else:
            # What the answer says it cost, counted in the cell's spend as it lands; the judge phase still to come is
            # counted beside it. A plain answer reports nothing. A call that raised, or was cancelled, counts nothing.
            sink.add_spend("candidate", blended_cost(telemetry.usage, _CANDIDATE_ROLE) if telemetry.usage else 0.0)
        # One call, answered: the kind's whole turn.
        telemetry = telemetry.model_copy(update={"turns_delivered": 1})
        evidence: JudgeEvidence | None = None
        if self._judge is not None:
            try:
                expected = test_case.host_payload[_EXPECTED_KEY] if self._classifies else None
                judged = answer.answer if isinstance(answer, WorldOutcome) else answer
                evidence = judge_evidence(self._judge, case, judged, expected=expected)
            except ValueError as unrenderable:
                # The judge's material is the rig: the cell is excluded, and with no evidence to read it
                # stores no answer either, since a judged kind's every stored answer carries its evidence.
                return CandidateOutput(infra_errors=[str(unrenderable)], telemetry=telemetry)
        claim_evidence: ClaimEvidence | None = None
        if self._claims is not None:
            graded = answer.answer if isinstance(answer, WorldOutcome) else answer
            if read is None and self._claims.reads_run_documents:
                raise _DocumentsUndeclared(
                    f"the runner answered case {_case_called(test_case, self._positions)} without saying what it "
                    f"read, and Claims {self._claims.name!r} reads the candidate's own documents "
                    "(grounded_in='run'): return Answer(value, documents=[...]), with documents=() where it read none",
                    kind=JUDGED_CALLABLE_KIND,
                    declared=self.judged_artifact,
                    has_evidence=evidence is not None,
                )
            try:
                claim_evidence = self._claims.evidence(
                    case,
                    graded,
                    cast(tuple[Document, ...], read) if read is not None else None,
                    returned=returned if isinstance(returned, Answer) else None,
                )
            except ValueError as unrenderable:
                # The cut and the case's documents are the rig: the cell is excluded, and stores no answer, since a
                # claims-graded answer is stored with what its claims are read from.
                return CandidateOutput(infra_errors=[str(unrenderable)], telemetry=telemetry)
        trace = [_as_stored(answer)]
        # Read off the answer as returned: its stored form may be a ``repr``, which hides what fields it has.
        payload: dict[str, JsonValue] | None = (
            {_FIELDS_PRESENT_KEY: {name: carries_field(answer, name) for name in self._fields}}
            if self._fields
            else None
        )
        measures: dict[str, bool | float | str] = {}
        if self._classifies:
            expected = test_case.host_payload[_EXPECTED_KEY]
            predicted = predicted_label(answer, self._label_field)
            measures[MATCH_MEASURE] = predicted == expected
            measures[CONFUSION_CELL_MEASURE] = confusion_cell(expected, predicted)
        for scorer in self._scorers:
            name = _scorer_name(scorer)
            try:
                score = scorer(case, answer)
            # prawduct:ok-broad-except — a scorer is the caller's grader, the rig: a raise excludes the cell and says which scorer
            except Exception as raised:
                said = _raised_words(f"the grader {name}", raised, test_case)
                contain(raised, log=log, what=said)
                return CandidateOutput(
                    output=trace,
                    infra_errors=[said],
                    judge_evidence=evidence,
                    claim_evidence=claim_evidence,
                    telemetry=telemetry,
                    kind_payload=payload,
                )
            # Held to its declaration first: a function grader's every value is a verdict or a reading, never a cell
            # to drop, so one its declaration cannot hold fails the run.
            if (contradicted := self._contradiction(name, score, _case_called(test_case, self._positions))) is not None:
                raise _GraderContradictsItsDeclaration(
                    contradicted,
                    kind=CALLABLE_KIND if self._judge is None and self._claims is None else JUDGED_CALLABLE_KIND,
                    declared=self.judged_artifact,
                    has_evidence=evidence is not None,
                )
            # Only a Measure, which declares itself, reaches here with no number; a function grader's True and False
            # (``bool`` is an ``int``) pass as 1 and 0.
            if not isinstance(score, int | float) or not math.isfinite(score):
                return CandidateOutput(
                    output=trace,
                    infra_errors=[f"the grader {name} returned {score!r}, not a finite number or a bool"],
                    judge_evidence=evidence,
                    claim_evidence=claim_evidence,
                    telemetry=telemetry,
                    kind_payload=payload,
                )
            measures[name] = float(score)
        return CandidateOutput(
            output=trace,
            host_measures=measures,
            judge_evidence=evidence,
            claim_evidence=claim_evidence,
            telemetry=telemetry,
            kind_payload=payload,
        )

    def _contradiction(self, name: str, score: object, case: str) -> str | None:
        """What is wrong with a function grader's value on ``case``, by what it declares it grades, and the fix;
        ``None`` where its declaration allows the value.

        A check allows Python's ``True`` and ``False``, and the plain numbers 0 and 1, alone: ``None`` (a function that
        falls off its end), a numpy bool or integer, a string or any other number is no verdict. A grader of a number
        allows a finite number, never a bool, inside the range declared for it when one is: ``None``, NaN, infinity, a
        string or a score off its scale is no reading, and a mean over the cells left would misstate it.
        """
        if name in self._checks:
            if type(score) is bool or (type(score) in (int, float) and score in (0, 1)):
                return None
            read = f"it is read as pass or fail (it is {self._checks[name]}), so it returns True or False"
            if score is None:
                return (
                    f"the grader {name} returned None on case {case}, and {read}: return one on every path (a "
                    "function that ends without a return returns None)"
                )
            if type(score) in (int, float):
                return (
                    f"the grader {name} returned {score!r} on case {case}, and {read}: declare what it grades, "
                    f"def {name}(case, out) -> float or grader({name}, range=(low, high)) for a number, or return a "
                    "bool for pass or fail"
                )
            kind = f"{type(score).__module__}.{type(score).__qualname__}"
            return (
                f"the grader {name} returned {score!r}, a {kind}, on case {case}, and {read}, Python's own: return "
                f"bool(...) of it to grade pass or fail, or declare a number, def {name}(case, out) -> float, to "
                "grade one"
            )
        if name not in self._numbers:
            return None
        declared = "given a range" if name in self._ranges else "annotated to return a number"
        if isinstance(score, bool):
            return (
                f"the grader {name} returned {score!r} on case {case}, a pass or fail, but it is {declared}, so its "
                f"False would read as a low score, never as a failed case: annotate it def {name}(case, out) -> bool "
                "to grade pass or fail, or return float(...) to grade a number"
            )
        if not isinstance(score, int | float) or not math.isfinite(score):
            read = f"it is {declared}, so it returns a finite number on every path"
            if score is None:
                return (
                    f"the grader {name} returned None on case {case}, and {read}: return one from every branch (a "
                    "function that ends without a return returns None)"
                )
            if isinstance(score, int | float):
                return (
                    f"the grader {name} returned {score!r} on case {case}, and {read}: NaN and infinity are no score, "
                    "so return a finite one, or raise where no score can be given"
                )
            kind = f"{type(score).__module__}.{type(score).__qualname__}"
            return (
                f"the grader {name} returned {score!r}, a {kind}, on case {case}, and {read}: return float(...) of "
                "it, a Python number"
            )
        if name in self._ranges and not self._ranges[name][0] <= score <= self._ranges[name][1]:
            forms = PageForms.off_page()
            low, high = (forms.echoed(end, measure=name).text for end in self._ranges[name])
            return (
                f"the grader {name} returned {score!r} on case {case}, outside the range {low} to {high} declared for "
                f"it: return a score on that scale, or declare the scale its scores have, "
                f"grader({name}, range=(low, high))"
            )
        return None


#: What each reserved case key (:data:`RESERVED_CASE_KEYS`) is and that it is withheld, said where a function raised
#: ``KeyError`` looking one up in a case that held it. ``id`` gives no reason beyond what it is: the remedy is enough.
_WITHHELD_WHY: dict[str, str] = {
    "id": (
        "names the case: the package reads it and withholds it from the runner and every grader; if your function "
        "needs the value, copy it into the case under another key as well"
    ),
    STRATUM_KEY: "is the kind of case, which the runner must not be told, so it is withheld from the runner and every grader",
    WORLD_KEY: (
        "is the case's starting state, which the agent reads through its world's tools, so it is withheld from the "
        "runner and every grader"
    ),
}


def _raised_words(whose: str, raised: Exception, test_case: EvalTestCase) -> str:
    """What a function the author wrote raised, as its cell's error says it: ``the candidate raised KeyError: 'x'``.

    A ``KeyError`` on a reserved key the case held (:data:`RESERVED_CASE_KEYS`) says the key is the package's and
    withheld, and why: the case as the author wrote it holds it, and the function was handed the case without it.
    """
    said = f"{whose} raised {type(raised).__name__}: {raised}"
    key = raised.args[0] if isinstance(raised, KeyError) and len(raised.args) == 1 else None
    if isinstance(key, str) and key in _reserved_keys_held(test_case):
        said += f"; the case's {key!r} {_WITHHELD_WHY[key]}"
    return said


def _reserved_keys_held(test_case: EvalTestCase) -> frozenset[str]:
    """The reserved keys (:data:`RESERVED_CASE_KEYS`) the case as its author wrote it held, each asked of the module
    that owns where it is kept: ``id`` and ``stratum`` this module stores as the test case's ``name`` and ``stratum``;
    ``world`` the world module keeps on the case's payload (:func:`~threetears.evals.quick.world.carries_a_starting_state`)."""
    held = {
        "id": test_case.name is not None,
        STRATUM_KEY: test_case.stratum is not None,
        WORLD_KEY: carries_a_starting_state(test_case),
    }
    return frozenset(key for key, carried in held.items() if carried)


def _case_called(test_case: EvalTestCase, positions: Mapping[str, int]) -> str:
    """What a case is called in an error line: its own ``id`` (``name``), else its place from 1 in the case list its
    runs store, read off ``positions`` (:func:`_case_names` calls it the same), else, where the kind was handed no
    order (a host's own kind), its stored id. No number is read off a case's id."""
    if test_case.name is not None:
        return test_case.name
    position = positions.get(test_case.id)
    return test_case.id if position is None else _place(position)


def _missed(expected: str) -> dict[str, bool | float | str]:
    """A classifier's verdict on a case its candidate raised on: a miss, predicted as no usable label.

    A raise — a refusal, a provider error — answered nothing, so a classifier counts it as it counts a
    blank answer: ``match`` False, and the expected label's confusion cell under :data:`UNUSABLE_ANSWER`.
    Landed rather than left absent because an absent ``match`` is in no rate: an arm that refused the
    cases it would have got wrong read more accurate than one that answered them, and its refusals were in
    none of its precision or recall.

    :param expected: The case's expected label.
    :return: The measures to land beside the failure.
    """
    return {MATCH_MEASURE: False, CONFUSION_CELL_MEASURE: confusion_cell(expected, UNUSABLE_ANSWER)}


async def _call_candidate(candidate: Candidate | ToolUsingCandidate, case: Any, tools: CellTools | None) -> Any:
    """Call the candidate on one case — with its tools, when it declares any — and surface a rig fault it met.

    A candidate handed no tools may be synchronous: it is called in a worker thread, so a blocking call does
    not stall the event loop the run's other arms and its timeouts run on, and whatever it returns is awaited
    when it is awaitable. Cells within one run are serial, so it is never called beside itself in one arm.

    :raises ApparatusError: A tool call met a rig fault, re-raised here even when the candidate caught it.
    """
    if tools is None:
        if _is_async_callable(candidate):
            return await cast(Candidate, candidate)(case)
        returned = await asyncio.to_thread(cast(Callable[[Any], Any], candidate), case)
        return await returned if inspect.isawaitable(returned) else returned
    try:
        returned = await cast(ToolUsingCandidate, candidate)(case, tools.for_candidate())
    except Exception:
        tools.raise_any_fault()
        raise
    tools.raise_any_fault()
    # What a grader sees of an agent on a world of lookups: its answer, and the calls it made.
    if isinstance(returned, Answer):
        return replace(returned, value=WorldOutcome(answer=returned.value, calls=tools.calls))
    return WorldOutcome(answer=returned, calls=tools.calls)


def _is_async_callable(candidate: object) -> bool:
    """Whether calling ``candidate`` returns a coroutine: an ``async def``, a partial of one, or an object with one as
    its ``__call__``.

    :param candidate: The callable.
    :return: ``True`` for an async callable; ``False`` for a plain function, which a call runs to its end.
    """
    if inspect.iscoroutinefunction(candidate):
        return True
    call = getattr(type(candidate), "__call__", None)
    return not inspect.isroutine(candidate) and inspect.iscoroutinefunction(call)


def _refuse_a_sync_candidate_handed_tools(arms: Sequence[CallableArm], *, why: str | None) -> None:
    """Refuse, before anything runs, a synchronous candidate that would be handed async tools it cannot await.

    :param arms: The arms.
    :param why: What the candidates are handed (``"tools"``, ``"a world's tools"``), or ``None`` when nothing is,
        and a synchronous candidate is called in a thread.
    """
    if why is None:
        return
    if sync := [
        getattr(arm.candidate, "__name__", None) or repr(arm.candidate)
        for arm in arms
        if not _is_async_callable(arm.candidate)
    ]:
        raise ValueError(
            f"{', '.join(sync)} is not an async function, and a candidate handed {why} must be one: its tools are "
            "async functions it awaits. Declare it `async def candidate(case, tools): ...` and await each tool call"
        )


def _as_stored(answer: Any) -> dict[str, Any]:
    """The answer as one stored JSON document: verbatim when JSON can hold it, its ``repr`` when not.

    The two keys differ so a reader of the trace can tell a value from a rendering of one. A pydantic model is
    stored as its JSON.
    """
    if isinstance(answer, BaseModel):
        return {"value": answer.model_dump(mode="json")}
    try:
        json.dumps(answer)
    except TypeError, ValueError:
        return {"repr": repr(answer)}
    return {"value": answer}


def _scorer_name(scorer: Scorer) -> str:
    return getattr(scorer, "__name__", "")


def _refuse_unnamed_or_repeated(scorers: Sequence[Scorer]) -> None:
    names = [_scorer_name(scorer) for scorer in scorers]
    if unnamed := [repr(scorer) for scorer, name in zip(scorers, names, strict=True) if not name.isidentifier()]:
        raise ValueError(
            f"a scorer's __name__ names its measure, and {', '.join(unnamed)} has none a measure can carry; "
            "write each scorer as a def"
        )
    if repeated := sorted({name for name in names if names.count(name) > 1}):
        raise ValueError(f"scorers named {', '.join(repeated)} more than once; each name is one measure")
    if taken := sorted(set(names) & _CLASSIFIER_NAMES):
        raise ValueError(
            f"a scorer named {', '.join(taken)} takes a measure the classifier track owns; to grade a classifier, "
            "grade it with a field grader (grader=['label']), and name any other scorer something else"
        )
    if core := sorted(set(names) & set(METRIC_DESCRIPTORS)):
        raise ValueError(
            f"a scorer named {', '.join(core)} takes the name of an engine core measure, so its grades would be read "
            "under the core's meaning, direction and range and pooled into the engine's own observations of it; "
            "rename the scorer's def (for example, " + ", ".join(f"{name}_grade" for name in core) + ")"
        )


def _expected_labels(cases: list[dict[str, Any]], expected: ExpectedLabel, names: list[str]) -> list[str]:
    """Each case's expected label, refusing a case whose label no confusion matrix could hold."""
    labels: list[str] = []
    for index, case in zip(names, cases, strict=True):
        try:
            label = expected(case)
        # prawduct:ok-broad-except — expected= is the caller's code: what it raises on a case is refused with that case named
        except Exception as raised:
            raise ValueError(f"case {index}: {type(raised).__name__}: {raised}") from raised
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"case {index} expects the label {label!r}; an expected label is a non-blank string")
        if label == UNUSABLE_ANSWER:
            raise ValueError(
                f"case {index} expects {UNUSABLE_ANSWER!r}, the label an unusable answer is counted under; a case "
                "expecting it would count an answer the classifier could not give as a match"
            )
        labels.append(label)
    return labels


def _refuse_an_undeclared_callable_contract(host: EvalHost, *, judged: bool) -> None:
    """Refuse a caller's host that has not declared what a eval's run's rig holds.

    A host with no contract for the kind holds its runs to every apparatus dimension
    (:meth:`~threetears.evals.kernel.host.profile.HostProfile.kind_contract`), so the blank simulator of
    every such run — and the blank judge of every unjudged one — reads as unrecoverable and confounds every
    comparison of two of them, silently. A judged kind's contract that leaves the judge unseated is the
    other half of that: a change of judge between two runs would read as no change at all. Both are
    refused here, before anything is stored, rather than discovered in an analysis.
    """
    profile = host.profile
    # The remedy names what a host imports from the ``quick`` root: the judged contract is not exported there, and
    # ``callable_kind_contracts()`` hands it over beside the unjudged one.
    kind, model = (
        (JUDGED_CALLABLE_KIND, "the judged contract callable_kind_contracts() returns")
        if judged
        else (CALLABLE_KIND, "CALLABLE_KIND_CONTRACT")
    )
    unseated = JUDGED_CALLABLE_UNSEATED if judged else CALLABLE_UNSEATED
    contract = next((declared for declared in profile.kinds if declared.kind == kind), None)
    remedy = (
        f"declare the {kind!r} kind's contract on its profile's kinds — {model}, or a "
        f"KindContract({kind!r}, seats=...) seating only apparatus of the host's own that the runs read"
        + (", beside the judge" if judged else "")
    )
    if contract is None or contract.seats is None:
        what = "no contract" if contract is None else "a contract that declares no seats"
        raise ValueError(
            f"host {profile.host_id!r} has {what} for the {kind!r} kind, so every eval's run would be held to "
            f"the apparatus it never has and every comparison of two would read undecided; {remedy}"
        )
    if seated := sorted(contract.seats & unseated):
        never = (
            "simulates nobody, and its spend ceiling is a condition beside the run"
            if judged
            else "is unjudged, simulates nobody, and its spend ceiling is a condition beside the run"
        )
        raise ValueError(
            f"host {profile.host_id!r} seats {', '.join(seated)} for the {kind!r} kind, which a eval's run never "
            f"has — it {never}; {remedy}"
        )
    if judged and _JUDGE_SEATS.name not in contract.seats and not set(_JUDGE_SEATS.pins) <= contract.seats:
        raise ValueError(
            f"host {profile.host_id!r} does not seat the judge for the {kind!r} kind, so two runs judged by "
            f"different models would compare as judged alike; {remedy}"
        )
    # The one overlay model a callable kind takes is a levers model: its levels are what an arm's levers turn.
    if (
        contract.overlays is not None and not issubclass(contract.overlays, CallableLevers)
    ) or contract.spec is not None:
        raise ValueError(
            f"host {profile.host_id!r} declares overlays or a spec for the {kind!r} kind, which an eval "
            f"neither turns nor states (its levers are declared with callable_kind_contracts); {remedy}"
        )


def _refuse_undeclared_measures(host: EvalHost, scorers: Sequence[Scorer]) -> None:
    measures = host.profile.measures
    if undeclared := [name for scorer in scorers if measures.get(name := _scorer_name(scorer)) is None]:
        raise ValueError(
            f"host {host.profile.host_id!r} declares no measure named {', '.join(undeclared)}; a host's scorers "
            "report into measures it declares, so register them on its profile's measures"
        )


def _place(index: int) -> str:
    """A case called by its place in the list given, from 1: the line of a cases file it is on, and the number the
    report page calls it by (:func:`~threetears.evals.analysis.report.aspect.common.case_namer`), never its index."""
    return str(index + 1)


def _case_names(cases: list[dict[str, Any]]) -> list[str]:
    """What each case is called in its results and in every error line: its own ``id``, else its place from 1
    (:func:`_place`).

    :raises ValueError: An ``id`` that is not a non-blank string or an int, or two cases called alike.
    """
    names: list[str] = []
    for index, case in enumerate(cases):
        if "id" not in case:
            names.append(_place(index))
            continue
        given = case["id"]
        if isinstance(given, bool) or not isinstance(given, str | int) or not str(given).strip():
            raise ValueError(
                f"case {_place(index)}'s id is {given!r}; a case's id names it in its results and errors, so it is a "
                "non-blank string or an int"
            )
        names.append(str(given))
    if repeated := sorted({name for name in names if names.count(name) > 1}):
        raise ValueError(
            f"more than one case is called {', '.join(map(repr, repeated))}; a case is called by its id, or by its "
            "place in the list (from 1) when it has none, and each name must be one case's"
        )
    return names


def _plain_cases(cases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The cases as plain JSON objects."""
    if isinstance(cases, Mapping | str) or not cases:
        raise ValueError("an eval needs a non-empty list of cases, each a mapping")
    plain: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        if not isinstance(case, Mapping) or not all(isinstance(key, str) for key in case):
            raise ValueError(f"case {_place(index)} is not a mapping with string keys: {case!r}")
        plain.append(dict(case))
    return plain


def _case_strata(cases: list[dict[str, Any]], names: list[str]) -> tuple[list[dict[str, Any]], list[str | None] | None]:
    """Each case with its ``stratum`` taken out of it, and the stratum each declared; the cases as given when none does.

    The stratum is metadata about the case, never stimulus: a case that says it is a lookalike tells the runner what
    to look out for. So it leaves the case before anything is handed it — the runner, every grader and the judge —
    and before the case set is addressed, so re-labelling a case keeps the case, its template and the history of
    every run over it.

    :raises ValueError: A case whose ``stratum`` is neither absent, ``None``, nor a non-blank string.
    """
    if not any(STRATUM_KEY in case for case in cases):
        return cases, None
    stripped: list[dict[str, Any]] = []
    strata: list[str | None] = []
    for name, case in zip(names, cases, strict=True):
        stratum = case.get(STRATUM_KEY)
        if stratum is not None and (not isinstance(stratum, str) or not stratum.strip()):
            raise ValueError(
                f"case {name}'s stratum is {stratum!r}; a stratum is a non-blank string naming the kind of case it is, "
                "or absent (or None) for a case that declares none"
            )
        strata.append(stratum)
        stripped.append({key: value for key, value in case.items() if key != STRATUM_KEY})
    return stripped, strata


def _template_id(
    cases: list[dict[str, Any]],
    labels: list[str] | None,
    judge: Judge | None,
    seeds: list[dict[str, Any]] | None = None,
    goal_checks: Sequence[str] = (),
    *,
    intent: str | None = None,
    claims: Claims | None = None,
) -> str:
    """The id the case set is addressed by: its cases, a classifier's expected labels and a judge's rubric with them.

    A classifier's labels are part of what its runs measure, so two classifier calls over one case list
    share a template only when they expect the same labels, and neither shares one with a scorer call.
    A rubric is the template's, so the same holds of two judged calls: one template per rubric, and none
    shared with an unjudged call. The judge's model is not part of it: that is the run's apparatus, which
    two runs of one template are compared on. A world run's starting states and goal checks are its cases'
    and its template's, so they are addressed too. A judged run's intent is what its judge reads as each
    case's task, so two judged calls that state different intents never share, or overwrite, one template. A claims
    grader's criterion is the template's too, and addressed. What a page calls its unit is not: it is presentation
    (:data:`~threetears.evals.schema.models.TEMPLATE_PRESENTATION_FIELDS`), so renaming it keeps the case set and
    the comparison over it.
    """
    addressed: Any = cases
    if labels is not None or judge is not None or seeds is not None or claims is not None:
        addressed = {"cases": cases}
        if labels is not None:
            addressed["expected"] = labels
        if judge is not None:
            # Less each dimension's judge declaration, which a Judge states for itself (``"builtin"`` unless a
            # dimension given says otherwise): it says who scores the rubric, not what the rubric is, so a case set's
            # id stays the one it was before dimensions declared their judge.
            addressed["rubric"] = [dim.model_dump(mode="json", exclude={"judge"}) for dim in judge.dims]
            addressed["intent"] = intent
        if seeds is not None:
            addressed["seeds"] = seeds
            addressed["goal_checks"] = list(goal_checks)
        if claims is not None:
            addressed["claims"] = claims.criterion.model_dump(mode="json")
    try:
        digest = canonical_digest(addressed)
    except TypeError as unencodable:
        raise ValueError(f"every case must be JSON: {unencodable}") from unencodable
    return f"{CALLABLE_HOST_ID}-{digest[:16]}"


_LIFECYCLE_STAMPS: set[str] = {"created_at", "updated_at"}


def _save_unless_unchanged(host: EvalHost, template: EvalTemplate, test_cases: Sequence[EvalTestCase]) -> None:
    """Store the template and its cases, leaving each one the store already holds unchanged as it is.

    Both are addressed by their content, so a second call over the same cases finds them stored. Saving them again
    would restamp ``updated_at``, and a template stamped after a run launched reads as edited since: that run's
    summary withholds its intent and a rejudge of it is refused. So a stored definition that matches this one in
    everything but its stamps is left alone, and one that differs (an unjudged template's intent, say) is a real
    edit, saved with its original ``created_at``. One that differs only in how a page prints it
    (:data:`~threetears.evals.schema.models.TEMPLATE_PRESENTATION_FIELDS`: a renamed unit) is saved with its
    original ``updated_at`` too, as authoring keeps it, since no run's reading of the template moved.

    A stored case's ``name`` is fill-only: a call fills it when the store holds none and never overwrites one, so a
    case renamed since (:func:`~threetears.evals.ops.case_rename`) keeps its name through the next call.
    """
    stored = host.storage.load_template(template.id, template.scope_id)
    if stored is None:
        host.storage.save_template(template)
    else:
        was, now = (held.model_dump(mode="json", exclude=_LIFECYCLE_STAMPS) for held in (stored, template))
        moved = {key for key in was.keys() | now.keys() if was.get(key) != now.get(key)}
        if moved:
            kept = {"created_at": stored.created_at}
            if moved <= TEMPLATE_PRESENTATION_FIELDS:
                kept["updated_at"] = stored.updated_at
            host.storage.save_template(template.model_copy(update=kept))
    _save_cases_unless_unchanged(host, test_cases)


def _save_cases_unless_unchanged(host: EvalHost, test_cases: Sequence[EvalTestCase]) -> None:
    """Store each case the store does not already hold unchanged (:func:`_save_unless_unchanged`'s cases): a stored
    case's ``name`` is fill-only, and one that differs in anything but its stamps is saved with its ``created_at``."""
    for test_case in test_cases:
        kept = host.storage.load_test_case(test_case.id, test_case.scope_id)
        if kept is not None and kept.name is not None:
            test_case = test_case.model_copy(update={"name": kept.name})
        if kept is None or kept.model_dump(mode="json", exclude=_LIFECYCLE_STAMPS) != test_case.model_dump(
            mode="json", exclude=_LIFECYCLE_STAMPS
        ):
            host.storage.save_test_case(
                test_case if kept is None else test_case.model_copy(update={"created_at": kept.created_at})
            )


def _arm_called(arm: CallableArm, model: str) -> str:
    """What a reader calls an arm: its name; a factorial's by its levels, as its author wrote them; else its model."""
    if arm.arm is not None:
        return arm.arm
    levels = [f"{lever} {level}" for lever, level in (arm.levers or {}).items()]
    return ", ".join([*([model] if arm.model is not None or not levels else []), *levels])


def _what_runs(
    arms: Sequence[CallableArm],
    scorers: Sequence[Scorer],
    judge: Judge | None,
    claims: Claims | None,
    world: World | None,
    fields: Sequence[str],
    written_in: Sequence[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """What each arm's run records of its runner, in arm order (a log's is of the cases it runs, so it is left empty
    here), and of everything else its answers come through, by what a reader calls it: each function that grades them,
    the model a judge or a claims grader asks and the functions it reads a case by, and a world's state and tools. A runner
    on a world is recorded as the agent it hosts. A field grader is this package's own, and a judge's client that states nothing of what it asks is left out. Reads source files."""
    reading = Reading(written_in)
    shown = (
        {}
        if judge is None or judge.case_material is None
        else {"the judge's case_material": shown_record(judge.case_material, reading)}
    )
    functions: dict[str, object] = {
        f"the grader {_scorer_name(scorer)}": scorer for scorer in scorers if _scorer_name(scorer) not in fields
    }
    functions |= {} if claims is None else claims.functions
    for name, client in (
        ("the judge", None if judge is None else judge.client),
        ("the claims grader", None if claims is None else claims.client),
    ):
        functions |= {} if asked_of(client) is None else {name: client}
    functions |= {} if world is None else {f"the tool {name}": act for name, act in world.functions.items()}
    if world is not None and world.state is not None:
        functions[f"the world's state {world.state.__name__}"] = world.state
    runners = [arm.candidate.agent if isinstance(arm.candidate, WorldRunner) else arm.candidate for arm in arms]
    return [{} if isinstance(runner, Log) else record_of(runner, reading) for runner in runners], {
        **shown,
        **{name: record_of(function, reading) for name, function in functions.items()},
    }


def _what_changed(
    host: EvalHost,
    earlier: EarlierComparison,
    keys: Sequence[tuple[str | None, str, str]],
    control_index: int,
    k: int,
    declared: str,
    cases: Sequence[EvalTestCase],
    names: Sequence[str],
    first_address: str,
) -> str | None:
    """What makes this launch another comparison than ``earlier``, as a clause; ``None`` where it continues it.

    ``declared`` is how this launch's host declares its measures and margins, as a run freezes them
    (``EvalRun.declared_measures``, ``declared_margins``). ``cases`` are this launch's cases as ``earlier``'s case set
    would store them, each at its place, and
    ``first_address`` the address of the cases ``earlier`` first ran, read off this launch's (``_template_id``, which
    covers their content, labels, seeds, rubric, intent and goal checks). Every case ``earlier`` ran must be stored at
    its place as this launch holds it, and a case appended must not be stored there otherwise (another comparison in
    the scope appended other cases to the same case set). Reads the store.
    """
    if k != earlier.k:
        return "the repeats per case changed"
    if set(keys) != set(earlier.arms) or len(keys) != len(earlier.arms):
        return "the arms changed"
    if keys[control_index] != earlier.control:
        return "the control changed"
    if any(arm.declared != declared for arm in earlier.arms.values()):
        return "a grader's margin, range or guard changed"
    if len(cases) < len(earlier.case_ids):
        return "a case run before was removed"
    unrun = set(earlier.unrun)
    for index, case in enumerate(cases):
        kept = host.storage.load_test_case(case.id, case.scope_id)
        held = index < len(earlier.case_ids)
        if held and earlier.case_ids[index] != case.id:
            return "the cases run before are not in the order they ran"
        if (held or kept is not None) and (
            kept is None
            or kept.model_dump(mode="json", exclude=_LIFECYCLE_STAMPS)
            != case.model_dump(mode="json", exclude=_LIFECYCLE_STAMPS)
        ):
            if held and case.id in unrun:
                return f"case {names[index]}, which the run that stopped held, was edited, moved or removed"
            if held:
                return f"case {names[index]} was edited, moved or removed"
            return f"another comparison in this scope added another case {names[index]} to the same cases"
    if first_address != earlier.template_id:
        return "the judge's rubric, the intent or the goal checks changed"
    return None


def _reads_otherwise(
    host: EvalHost,
    earlier: EarlierComparison,
    keys: Sequence[tuple[str | None, str, str]],
    runs: Sequence[EvalRun],
    scope_id: str,
) -> bool:
    """Whether a run launched to continue ``earlier`` is not its arm's earlier runs measured alike: another variant
    key, another measurement context (which holds the graders' and the judge's definitions), or other declarations
    of the graders. Reads the store."""
    for key, run in zip(keys, runs, strict=True):
        arm = earlier.arms[key]
        stored = host.storage.load_eval_run(run.id, scope_id)
        if stored is None:
            return True
        declared = canonical_json(
            {
                "measures": {
                    name: declared.model_dump(mode="json") for name, declared in stored.declared_measures.items()
                },
                "margins": stored.declared_margins,
            }
        )
        # A run whose every cell its arm's earlier runs recorded holds no result to read a variant from.
        variant = variant_key_of_run(list_results(host.storage, run.id, scope_id))
        if (
            (variant is not None and variant != arm.variant_key)
            or stored.context_key != arm.context_key
            or declared != arm.declared
        ):
            return True
    return False


def _recorded_cells(
    host: EvalHost, run_ids: Sequence[tuple[str, ...]], cases: set[str], scope_id: str
) -> list[StoredCells | None]:
    """Each arm's cells of ``cases`` its runs ``run_ids`` recorded, as the done cells its continuation's run counts and
    never runs again (``KindWiring.observed``); ``None`` for an arm with none. A row that records no answer is not
    recorded and its cell runs again, by the take-up's own rule
    (:func:`~threetears.evals.kernel.result_condition.runs_again`): a cell an interrupt cut, a call the account refused,
    a model the provider did not serve.

    :param host: The host whose store holds the runs.
    :param run_ids: Each arm's earlier runs, in arm order.
    :param cases: The cases the continuation runs.
    :param scope_id: The scope.
    :return: Each arm's recorded cells, in arm order.
    """
    observed: list[StoredCells | None] = []
    for held in run_ids:
        done = tuple(
            StoredCell.from_result(result)
            for run_id in held
            for result in list_results(host.storage, run_id, scope_id)
            if result.test_case_id in cases and not runs_again(result)
        )
        observed.append(StoredCells(done=done) if done else None)
    return observed


def _archive_run_ids(host: EvalHost, run_ids: Sequence[str], scope_id: str) -> None:
    """Archive runs launched to continue a comparison they could not: kept, and restorable, but out of every listing
    and reading."""
    for run_id in run_ids:
        set_run_archived(host.storage, run_id, scope_id, archived=True, profile=host.profile)


def _seed_judge_examples(
    host: EvalHost, template: EvalTemplate, judge: Judge, expected: ExpectedLabel | None = None
) -> None:
    """Store ``judge``'s examples as authored cases of the judge template ``<template id>-judge``, in its case set.

    The examples are asked under ``template``'s intent, as its answers are, and each against its case as a cell's judge
    reads one (:func:`_examples_as_judged`), so a judge campaign over them measures the judge on the question the run
    asks it. The judge template and the case set are both named ``<template id>-judge``; seeding the same examples
    again names the stored cases, and a changed list mints the set's next version, listing exactly the examples given.
    """
    examples = EvalTemplate(
        id=f"{template.id}-judge",
        scope_id=template.scope_id,
        name=f"judge examples for {template.id}",
        intent=f"Grade answers to {template.id} as its judge should, on the examples written for it.",
        candidate_kind=JUDGE_KIND,
    )
    _save_unless_unchanged(host, examples, [])
    freeze_judge_cases(
        host.storage,
        template=examples,
        scope_id=template.scope_id,
        authored=judge.authored_cases(
            intent=template.intent, evidence=[evidence for _, evidence in _examples_as_judged(judge, expected)]
        ),
        case_set=examples.id,
    )


def _examples_as_judged(judge: Judge, expected: ExpectedLabel | None) -> list[tuple[dict[str, Any], JudgeEvidence]]:
    """Each of ``judge``'s examples as a cell's judge reads its answer: the case it answers, and the evidence.

    The case is the example's less its reserved keys (:data:`RESERVED_CASE_KEYS`: ``id``, ``stratum``, ``world``), as
    every cell's case is, and on a classifier eval the label the case expects is left out of the material shown, as a
    cell's is (:func:`~threetears.evals.quick.judged.judge_evidence`'s ``expected``). An example whose case holds no
    label has none to hide: a cell's case always holds one, and an example's need not.

    :param judge: The judge, with its examples.
    :param expected: The label a case expects, as the eval's cells read it; ``None`` on an eval with no classifier.
    :return: Each example's case and evidence, in order.
    :raises ValueError: The judge's ``case_material`` raised on an example's case, or rendered no text.
    """
    judged: list[tuple[dict[str, Any], JudgeEvidence]] = []
    for example in judge.examples:
        case = {key: value for key, value in example.case.items() if key not in RESERVED_CASE_KEYS}
        label: str | None = None
        if expected is not None:
            try:
                label = expected(case)
            except ValueError:
                label = None  # NOSILENT: an example's case holding no label has no answer key to hide
        judged.append((case, judge_evidence(judge, case, example.answer, expected=label)))
    return judged


#: Why the grading of a judge's examples stopped short, where the eval's cost cap stopped it on priced spend: a clause
#: that follows "since", completed by what the eval landed against its cap.
_EXAMPLES_CAPPED = "the eval's cost cap stopped the grading"

#: A repeat's verdict where the judge answered that it could not tell.
_CANNOT_TELL = "can't tell"


async def grade_judge_examples(
    host: EvalHost,
    judge: Judge,
    template_id: str,
    scope_id: str,
    *,
    k: int,
    expected: ExpectedLabel | None = None,
    max_cost_usd: float | None = None,
    landed_usd: float | None = 0.0,
) -> JudgeExamples:
    """Grade each of ``judge``'s examples ``k`` times through the call the run's answers are graded by.

    The judge service is built as each arm's launcher builds it (:func:`~threetears.evals.run.build_judge_service` over
    the run's template, on the judge's lent client), and each example is asked through the runner's own judge phase
    (``judge_dims``, its one dimension) under a context built as a cell's is: the template's intent, the example's case
    as a case's variation, and its answer rendered against its case's material as a runner's answer is
    (:func:`_examples_as_judged`: the case less its reserved keys, a classifier's label left out). So the prompt, the
    criterion's wording, its scale and the settings it is sent at are the run's: the reading is of the judge as the
    run used it. A call that fails or will not parse is a repeat with no verdict, and the rest go on.

    **Spend.** Every call is the judge's, made outside any run, so each goes as a judge repeat's does: admitted before
    it is made, through an :class:`~threetears.evals.kernel.OutOfRunBudget` with no out-of-run cap of its own (the
    eval's cap holds it, below), and written to the out-of-run ledger as it is made
    (:class:`~threetears.evals.schema.OutOfRunSpend`, purpose ``judge``, stamped with the template). It is tallied
    under the ``judge`` role on the reading, apart from every arm's results. Under a cost cap it is held to
    what the arms left, by the rule a run's cap holds its cells to: before each call the arms' landed spend and the
    examples' own so far are read against the cap, and once they are over it no further call is made, so the call
    that crosses it lands whole and the eval ends over its cap by up to that one call, which the reading says with the
    figures. Spend nobody priced, the arms' or the examples', stops the grading too, as unpriced spend stops a capped
    run: a cap cannot bound what it cannot price. The reading says which stopped it.

    **A grading that fails** (the template gone from the store, a judge config the scope will not build or a host with
    no completion clients, a judge completion that breaks the protocol: each its own type) is contained and said on the
    reading, so the arms' spent results still reach the eval's result. The example it failed on keeps the verdicts it
    was given, so one already graded wrong reads as a miss with them; it and the examples not yet graded are named not
    graded in full, with the cause, only where they hold no miss. Any other exception is the engine's fault, never a
    grading's, and reaches the caller.

    :param host: The host the run ran in, whose store holds its template and takes the ledger rows.
    :param judge: The judge, with at least one example.
    :param template_id: The template every arm ran, whose intent and rubric the judge read.
    :param scope_id: Its scope.
    :param k: How many times each example is graded: the eval's repeats.
    :param expected: The label a case expects, as the eval's cells read it (left out of what the judge reads), or
        ``None`` on an eval with no classifier.
    :param max_cost_usd: The eval's cost cap, over every arm and these calls; ``None`` for none.
    :param landed_usd: What the arms' results cost, summed; ``None`` where any went unpriced.
    :return: Each example's grades, in order, and what the calls cost.
    """
    budget = OutOfRunBudget(
        store=host.storage,
        scope_id=scope_id,
        cap_usd=None,
        template_id=template_id,
        blocking_executor=host.blocking_executor,
    )
    forms = PageForms.off_page()
    calls = unpriced = 0
    priced: list[float] = []
    stopped: str | None = None
    grades: list[ExampleGrade] = []
    grading: tuple[Example, str, str, list[str], list[str]] | None = None
    try:
        template = await run_blocking(host.blocking_executor, host.storage.load_template, template_id, scope_id)
        if template is None:
            raise NotFoundError("template", template_id, remedy=FIND_TEMPLATE)
        run_judge = await run_blocking(
            host.blocking_executor,
            partial(
                build_judge_service,
                replace(host, clients=judge.clients()),
                template,
                judge.model,
                judged_artifact=JudgedArtifact.DOCUMENT,
            ),
        )
        # The run's judge, each client sending only what was admitted against the ledger's budget, as a judge repeat's
        # does: the service the run's configs built, over the judge's lent client.
        lent = judge_clients_for_run(judge.clients(), judge.model)

        def budgeted(model: str | None, temperature: float | None) -> BudgetedJudgeClient:
            return BudgetedJudgeClient(lent(model, temperature), budget)

        service = JudgeService(
            client_factory=budgeted, configs=run_judge.configs, failure_describer=host.failure_describer
        )
        judged = _examples_as_judged(judge, expected)
        scales = {dim.name: dim.scale for dim in template.rubric}
        authored = judge.authored_cases(intent=template.intent, evidence=[evidence for _, evidence in judged])
        for index, (example, written, (case, evidence)) in enumerate(
            zip(judge.examples, authored, judged, strict=True)
        ):
            dim = written.criterion.name
            context = build_judge_context(
                template=template,
                test_case=EvalTestCase(
                    id=f"{template.id}-example-{index}",
                    scope_id=scope_id,
                    template_id=template.id,
                    variation_params=stored_variation(case),
                ),
                goal_outcomes=[],
                judged_artifact=JudgedArtifact.DOCUMENT,
                judge_evidence=evidence,
            )
            verdicts: list[str] = []
            errors: list[str] = []
            # What this example has been given so far, so a grading that fails partway keeps it (and its misses).
            grading = (example, dim, _verdict_word(scales[dim], written.expected_score), verdicts, errors)
            for _repeat in range(k):
                if stopped is not None:
                    break
                if max_cost_usd is not None:
                    if landed_usd is None:
                        stopped = "the arms spent what nobody priced, which the eval's cost cap cannot bound"
                    elif unpriced:
                        stopped = (
                            "the judge's calls on the examples spent what nobody priced, which the eval's cost cap "
                            "cannot bound"
                        )
                    elif (landed := landed_usd + math.fsum(priced)) > max_cost_usd:
                        stopped = (
                            f"{_EXAMPLES_CAPPED}, the eval having landed {forms.money_limit(landed).text}, over its "
                            f"{forms.money_limit(max_cost_usd).text} cap"
                        )
                    if stopped is not None:
                        break
                # Admitted before it is made, every attempt the judge phase may send (a reply that will not parse is
                # asked again), each ledgered as it is made; an attempt never sent is never ledgered.
                for request in judge_requests(
                    template=template, judge_service=service, context=context, only=frozenset({dim})
                ):
                    service.client_for(request).admit([planned_judge_call(request)] * JUDGE_CALL_ATTEMPTS)
                ((_dim, outcome),) = await judge_dims(
                    template=template, judge_service=service, context=context, only=frozenset({dim})
                )
                if outcome.usage is not None:
                    calls += outcome.usage.calls
                    if outcome.usage.cost_usd is None:
                        unpriced += outcome.usage.calls
                    else:
                        priced.append(outcome.usage.cost_usd)
                if outcome.score is not None:
                    verdicts.append(_verdict_word(scales[dim], outcome.score.score))
                elif outcome.cannot_tell is not None:
                    verdicts.append(_CANNOT_TELL)
                else:
                    errors.append(outcome.error or "the judge's call returned nothing")
            grades.append(
                ExampleGrade(
                    example=example,
                    dimension=dim,
                    expected=grading[2],
                    verdicts=tuple(verdicts),
                    errors=tuple(errors),
                )
            )
            grading = None
    # The conditions a grading meets past the arms, each its own type: the template gone from the store
    # (NotFoundError), a judge config the scope will not build (ValidationFailedError), a host with no completion
    # clients (RefusedInput), a judge completion that breaks the protocol (CompletionProtocolDefect). Anything else is
    # the engine's own fault, and reaches the caller.
    except (NotFoundError, ValidationFailedError, RefusedInput, CompletionProtocolDefect) as failed:
        contain(
            failed,
            log=log,
            what=f"the judge's examples for template {template_id!r} were not graded in full: {failed}",
            level="error",
        )
        stopped = f"the grading failed ({type(failed).__name__}: {failed})"
        # What was spent is what the ledger holds: the call the failure surfaced on was made and written, though no
        # outcome came back to tally it.
        rows = [*budget.recorded, *budget.unrecorded]
        calls = len(rows)
        priced = [row.cost_usd for row in rows if row.cost_usd is not None]
        unpriced = calls - len(priced)
        # The example the grading failed on keeps the verdicts it was given: one already graded wrong is a miss, and
        # reads as one, its verdicts so far beside it; only one with no miss reads "not graded in full".
        if grading is not None:
            example, dim, expected_word, verdicts, errors = grading
            grades.append(
                ExampleGrade(
                    example=example,
                    dimension=dim,
                    expected=expected_word,
                    verdicts=tuple(verdicts),
                    errors=tuple(errors),
                )
            )
        # The examples the grading never reached, each named not graded: its dimension and verdict as written.
        grades += [
            ExampleGrade(
                example=example,
                dimension=judge.dim_name(example.dimension),
                expected=str(example.expected),
                verdicts=(),
            )
            for example in judge.examples[len(grades) :]
        ]
    spend = RoleSpend(
        role="judge", calls=calls, cost_usd=math.fsum(priced) if priced else None, unpriced_calls=unpriced
    )
    return JudgeExamples(grades=tuple(grades), repeats=k, spend=spend, stopped=stopped)


def _verdict_word(scale: RubricScale, score: int) -> str:
    """A judge's score as a verdict is written: ``pass`` or ``fail`` on a pass/fail scale, the score on another."""
    if scale == "pass_fail":
        return next(word for word, value in PASS_FAIL_SCORES.items() if value == score)
    return str(score)


def _case_payload(case: dict[str, Any], label: str | None, seed: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``host_payload`` a case's stored test case carries: the case, verbatim, a classifier's expected label, and a world case's starting state."""
    labelled = {} if label is None else {_EXPECTED_KEY: label}
    seeded = {} if seed is None else world_case_payload(seed)
    return {_CASE_KEY: case, **labelled, **seeded}


@dataclass(frozen=True)
class CallableArm:
    """One arm a one-call launch runs: the candidate, the model its run is labelled by, and its other levers.

    :ivar candidate: The candidate under test.
    :ivar model: The model the caller named for the arm, stored as its run's candidate model and recorded as chosen;
        ``None`` when the caller named none.
    :ivar levers: The arm's level of every other lever, by name, or ``None`` for none.
    :ivar arm: The arm's name, stated on its run as its level of :data:`ARM_LEVER` (and as its subject), for a
        host that declares that lever (``callable_host(arms=True)``); ``None`` names no arm.
    :ivar default_model: What an arm that names no model is labelled by, stored as its run's candidate model and
        recorded as inherited: the candidate runs as itself, so nothing moved it off its own model. ``None``
        takes the candidate's ``__name__``.
    """

    candidate: Candidate | ToolUsingCandidate | WorldAgent | Log
    model: str | None = None
    levers: Mapping[str, str] | None = None
    arm: str | None = None
    default_model: str | None = None


@dataclass(frozen=True)
class _WiredArm:
    """One arm as its launcher wires it: the levels its run is launched at, and the factory building its cells' kind."""

    model: str
    levers: dict[str, Any]
    kind_factory: KindFactory
    arm: str | None = None
    shared_subject: str | None = None
    #: Whether the caller named ``model``. One it did not is launched as the kind's default, so the run records
    #: its model inherited rather than chosen, and no surface reads the label as a model moved off production.
    named: bool = True
    #: The cells of its run's cases this arm's earlier runs recorded (a continued comparison's), which its run counts
    #: as done and never runs again (``KindWiring.observed``); ``None`` runs every cell.
    observed: StoredCells | None = None
    #: What its run records of its runner and of what graded it (:mod:`threetears.evals.quick.ran`).
    ran: Mapping[str, Any] = field(default_factory=dict)

    @property
    def requested_model(self) -> str | None:
        """The model the launch names for this arm: the caller's, or ``None`` to run on the kind's default."""
        return self.model if self.named else None

    @property
    def subject(self) -> str:
        """The run's subject: the one every arm of the launch shares when it names one, else the arm's name, else its model."""
        if self.shared_subject is not None:
            return self.shared_subject
        return self.arm if self.arm is not None else self.model


def judging_client(judge: Judge | None, claims: Claims | None) -> tuple[CompletionClients, str] | None:
    """The client factory an eval's judge phase is built on, and the model it pins: the ``Judge``'s, else the
    ``Claims``'s; ``None`` for an eval no model grades.

    The two share one model (:func:`~threetears.evals.quick.graders.plan_graders` refuses two), since a run's judge
    phase grades its rubric and its claims on one judge.
    """
    if judge is not None:
        return judge.clients(), judge.model
    if claims is not None:
        return claims.clients(), claims.model
    return None


def _admit_nothing_to_check(_checked: object) -> None:
    """A template check of a host with nothing to check: it admits."""


def _launch_host(
    host: EvalHost,
    arms: Sequence[_WiredArm],
    cases: list[EvalTestCase],
    judge: Judge | None,
    world: World | None = None,
    *,
    max_cost_usd: float | None = None,
    cell_timeout_s: float | None = None,
    preparing: Sequence[_WiredArm] = (),
    claims: Claims | None = None,
) -> LaunchHost:
    """``host`` as a launching host whose one kind runs each arm's kind over ``cases``, judged by ``judge`` when given.

    Every arm is launched into one group (:func:`_launch_arms`), each through its own
    :func:`~threetears.evals.run.start_run` call, so the launcher is asked once per arm and wires the arm the
    request names: the one at the request's candidate model, overlays and subject. Arms that share one subject
    and differ only on the arm lever, which rides on the run's payload rather than the request, are told apart
    by ``preparing``: the arm whose ``start_run`` call is in progress, which the caller sets before each call (a
    launch into a caller's group prepares its one run inside that call).

    A judged kind's launcher builds its judge as every judged launcher does, with
    :func:`~threetears.evals.run.build_judge_service` over the run's template, on a host whose client
    factory lends the judge's client — so the run's judge pin, its per-dimension attribution and the
    service that scores it come from one resolution. A claims grader is judged the same way, on its own lent client
    where there is no ``Judge`` (the two share one model), and its web search, if it has one, is the run's.
    """
    declared: WorldRegistry | None = host.profile.world
    lent = judging_client(judge, claims)
    kind_name = CALLABLE_KIND if lent is None else JUDGED_CALLABLE_KIND

    def place(_run: EvalRun) -> dict[str, WorldPlacement]:
        assert declared is not None
        if world is None or not world.stateful:
            # A run with no world of state attaches no carrier, so every dimension a host's world declares is out of
            # play.
            return declared.place(seeded=(), carriers=())
        # Every case of a world run sets every dimension, through the one carrier the world is.
        return declared.place(seeded=world.dimension_names, carriers=(world.name,))

    def arm_of(request: LaunchRequest) -> _WiredArm:
        levels = {} if request.overlays is None else request.overlays.model_dump(mode="json")
        for arm in preparing or arms:
            if (
                arm.requested_model == request.candidate_model
                and arm.levers == levels
                and arm.subject == request.subject_id
            ):
                return arm
        raise ValueError(f"no arm of this launch runs model {request.candidate_model!r} at levers {levels!r}")

    async def launch(request: LaunchRequest) -> EvalRun:
        arm = arm_of(request)
        run_judge: RunJudge | None = None
        if lent is not None:
            clients, judge_model = lent
            # It reads the judge configs the template names from the store, so it runs off the loop. A claims-only
            # eval's kind renders nothing for a rubric: its criterion is graded by the judge alone.
            run_judge = await run_blocking(
                host.blocking_executor,
                partial(
                    build_judge_service,
                    replace(host, clients=clients),
                    request.template,
                    judge_model,
                    judged_artifact=JudgedArtifact.UNJUDGED if judge is None else JudgedArtifact.DOCUMENT,
                ),
            )
        subject = SubjectSnapshot(
            subject_id=arm.subject,
            subject_label=arm.subject,
            state={},
            captured_at=launch_host.clock().isoformat(),
        )
        return await launch_run(
            launch_host,
            request,
            KindWiring(
                kind_factory=arm.kind_factory,
                subject=subject,
                test_cases=cases,
                judge=run_judge,
                payload=_arm_payload(arm.arm, arm.ran),
                default_candidate_model=None if arm.named else arm.model,
                # What every kind the factory builds declares — the callable kind's, which a world cell adopts.
                max_concurrent_cells=CallableKind.max_concurrent_cells,
                observed=arm.observed,
                web_search=claims.search if claims is not None else None,
            ),
        )

    # The judge pin is the one launch argument a judged kind honours: an eval names its judge's model. No cassette
    # mode is: a world of lookups records and replays its own answers (ToolRecording), never the engine's corpus.
    unhonoured: set[LaunchArgument] = {"simulator_model", "judge_config_ids", "n_variations", "cassette_mode"}
    if lent is None:
        unhonoured.add("judge_model")

    def resolve_subject(subject_id: str, _scope_id: str) -> UnknownSubject | None:
        # A one-call run's subjects are its arms' own, named by the caller as it launched them.
        held = {arm.subject for arm in (*arms, *preparing)}
        if subject_id in held:
            return None
        return UnknownSubject(remedy=f"this call's arms measure {', '.join(sorted(held))}")

    # A one-call template states its intent, its goal checks and, judged, its rubric; a world reaches a cell through
    # each case's own seed. Every other field would be stated and never acted on.
    ignored: set[TemplateField] = {
        "tools_required",
        "tools_allowed",
        "variation_axes",
        "conversation",
        "world_seed",
        "preconditions",
        "goal_check_controls",
    }
    if judge is None:
        ignored.add("rubric")
    if claims is None:
        ignored.add("claim_criteria")
    # The launch registry is the template checks' ``kinds``. A one-call run admits no template through the engine, so
    # each check admits: a decision stated here rather than a default.
    checks = TemplateChecks(
        require_known_tools_allowed=_admit_nothing_to_check,
        refuse_undeclared_world_seed=_admit_nothing_to_check,
        refuse_undeliverable_template=_admit_nothing_to_check,
        refuse_inadmissible_template_case=_admit_nothing_to_check,
        kinds={
            kind_name: LaunchableKind(
                launch=launch,
                resolve_subject=resolve_subject,
                unhonoured_launch_arguments=frozenset(unhonoured),
                ignored_template_fields=frozenset(ignored),
            )
        },
    )
    launch_host = LaunchHost(
        eval_host=replace(host, template_checks=checks),
        settings=partial(_launch_settings, len(arms), max_cost_usd, cell_timeout_s),
        job_timeout_factory=default_job_timeout,
        world_placements=place if declared is not None else None,
    )
    return launch_host


def _world_seeds(
    world: World | None,
    seeds: Sequence[Any] | None,
    goal_checks: Sequence[str],
    host: EvalHost | None,
    names: list[str],
) -> list[dict[str, Any]] | None:
    """Each case's starting state for a world with state, or ``None`` for any other run, refusing an incoherent one.

    :param world: The runner's world, or ``None``.
    :param seeds: Each case's ``world``, as the cases carried it (``None`` where a case carried none), or ``None`` when
        no case carried one.
    :param goal_checks: The expression graders.
    :param host: The caller's own host, or ``None``.
    :param names: What each case is called.
    :raises ValueError: A goal check, or a case's ``world``, with no world with state to read or seed; a case of a world
        with state that carries no ``world``, or one the state refuses; a goal check reading state or naming a
        tool the world lacks; or a given host that does not declare the world.
    """
    if world is None or not world.stateful:
        if goal_checks:
            raise ValueError(
                f"the expression graders {', '.join(map(repr, goal_checks))} read a world's state, and the runner "
                "acts on none: run the agent on a world with state (World(State, tools=[...])(agent))"
            )
        if seeds is not None:
            raise ValueError(
                "the cases carry a starting state under 'world', and the runner acts on no world with state: run the "
                "agent on one (World(State, tools=[...])(agent)), or rename the key"
            )
        return None
    if host is not None and host.profile.world is not world.registry:
        raise ValueError(
            f"host {host.profile.host_id!r} does not declare world {world.name!r}; build it with as_host over the "
            "evals that run on it, so the run's world and its host's are one"
        )
    world.refuse_unreadable(goal_checks)
    given = list(seeds) if seeds is not None else [None] * len(names)
    if missing := [name for name, seed in zip(names, given, strict=True) if seed is None]:
        raise ValueError(
            f"a world with state seeds each case's starting state from its 'world', and case(s) "
            f"{', '.join(missing)} carry none"
        )
    return [world.refuse_unseedable(seed, case=name) for name, seed in zip(names, given, strict=True)]


def _kind_factory(
    candidate: Candidate | WorldAgent,
    scorers: Sequence[Scorer],
    *,
    classifies: bool,
    label_field: str | None,
    judge: Judge | None,
    world: World | None,
    recording: ToolRecording | None,
    ranges: Mapping[str, tuple[float, float]],
    positions: Mapping[str, int],
    claims: Claims | None = None,
    fields: Sequence[str] = (),
) -> KindFactory:
    """The factory building each cell's kind: one :class:`CallableKind` for every cell, or a world cell's own kind,
    each naming a case by its index in ``positions``, the stored case list (:func:`_case_called`)."""
    if world is None or not world.stateful:
        kind = CallableKind(
            cast(Candidate | ToolUsingCandidate, candidate),
            scorers,
            classifies=classifies,
            label_field=label_field,
            judge=judge,
            tools=None if world is None else world.functions,
            recording=recording,
            ranges=ranges,
            positions=positions,
            claims=claims,
            fields=fields,
        )
        return lambda _cell: kind
    stateful = world

    def over(acting: Candidate) -> CallableKind:
        return CallableKind(
            acting,
            scorers,
            classifies=classifies,
            label_field=label_field,
            judge=judge,
            ranges=ranges,
            positions=positions,
            claims=claims,
            fields=fields,
        )

    def cell_kind(context: CellContext) -> WorldCellKind:
        return WorldCellKind(stateful, cast(WorldAgent, candidate), over, context)

    return cell_kind


def _logged_kind_factory(
    log: Log,
    logged: Mapping[str, list[Answer]],
    case_of: Mapping[str, str],
    scorers: Sequence[Scorer],
    *,
    classifies: bool,
    label_field: str | None,
    judge: Judge | None,
    ranges: Mapping[str, tuple[float, float]],
    positions: Mapping[str, int],
    claims: Claims | None = None,
    fields: Sequence[str] = (),
) -> KindFactory:
    """The factory building each cell's kind for a logged runner: the cell's case and repeat served from the log,
    each naming a case by its index in ``positions``, the stored case list (:func:`_case_called`)."""

    def cell_kind(context: CellContext) -> CallableKind:
        served = log.runner(logged, case_of[context.test_case.id], context.k_iteration)
        return CallableKind(
            served,
            scorers,
            classifies=classifies,
            label_field=label_field,
            judge=judge,
            ranges=ranges,
            positions=positions,
            claims=claims,
            fields=fields,
        )

    return cell_kind


def _runner_doc(candidate: object) -> str | None:
    """The docstring a runner states what each case asks in: a logged runner states none."""
    return None if isinstance(candidate, Log) else inspect.getdoc(candidate)


def _template_intent(arms: Sequence[CallableArm], graded_by: str, intent: str | None) -> tuple[str, str | None]:
    """What the one template every arm shares says its cases ask, and where that came from.

    ``intent`` when given; else the candidates' docstring, when every arm's has one and they share its
    first line; else a generic sentence.

    :return: The intent, and its source as a summary names it: ``None`` for the ``intent`` given, else a phrase
        saying which docstring it was read from or why it is the generic sentence.
    """
    if intent is not None:
        return intent, None
    firsts = {doc.splitlines()[0] if (doc := _runner_doc(arm.candidate)) else None for arm in arms}
    first = next(iter(firsts)) if len(firsts) == 1 else None
    if len(arms) > 1:
        if first:
            return first, "from the docstring every arm's candidate shares"
        lacking = "the arms' runners share no docstring first line"
    else:
        name = getattr(arms[0].candidate, "__name__", None) or arms[0].model or "the candidate"
        if first:
            return first, f"from {name}'s docstring"
        lacking = f"{name} has no docstring"
    return f"Answer each case so that {graded_by} the answer well.", f"a generic default: {lacking}"


@dataclass(frozen=True)
class Launched:
    """What :func:`launch_arms` launched and reads, arm by arm in arm order.

    :ivar summaries: Each arm's summary over every run it reads: one run, or a continued comparison's runs as one.
    :ivar run_ids: Each arm's runs, oldest first.
    :ivar launched: The runs this call launched, which a refusal after the run archives; none where a continued
        comparison had no case to add.
    :ivar continued: Whether it continued an earlier comparison.
    :ivar said: The sentence saying how the comparison ran (:func:`~threetears.evals.quick.continuation.continued_sentence`
        or :func:`~threetears.evals.quick.continuation.new_comparison_sentence`); ``None`` with no earlier comparison.
    :ivar code_since: What is known of the code its earlier cases ran on, where a runner's or a grader's changed since or
        that is not known (:func:`~threetears.evals.quick.continuation.code_since`): what opens its print and its page.
    :ivar cancelled: Whether the call was cancelled while its runs ran: its runs are settled cancelled, every result
        they recorded kept, and it is handed to the caller's ``on_cancel`` to file before the cancel goes on.
    """

    summaries: list[EvalSummary]
    run_ids: list[tuple[str, ...]]
    launched: list[str]
    continued: bool = False
    said: str | None = None
    code_since: CodeSince | None = None
    cancelled: bool = False


class InterruptedFiling:
    """One filing of what an interrupted comparison recorded: run once, on a worker thread, and said on stderr where it
    does not complete.

    **On a thread, whole.** A second Ctrl+C under ``asyncio.run`` leaves the loop and cancels every task on it, so a
    filing that is a task is cut wherever it awaits, and beginning it again could write beside the first one's store
    call, which its thread is still making. Nothing cancels a thread's work, and the closing loop runs until the task
    waiting for it ends; where a further interrupt gives that wait up too, the interpreter waits for the thread itself.
    """

    def __init__(self, work: Callable[[], str | None]) -> None:
        """Hold the filing.

        :param work: Files what was recorded, and returns why it did not where it filed nothing.
        """
        self._work = work

    async def to_its_end(self, executor: Executor | None) -> KeyboardInterrupt | None:
        """Run the filing and wait for it to end, through every cancel and interrupt that lands meanwhile.

        :param executor: Where it runs; ``None`` for the loop's default executor.
        :return: The first ``KeyboardInterrupt`` that landed in this wait, for the caller to raise; ``None`` for none.
        """
        # Said as the process exits unless the filing ends first: it may never be begun, or be given up on.
        atexit.register(self._cut_short)
        begun = asyncio.get_running_loop().run_in_executor(executor, partial(copy_context().run, self._file))
        interrupted: KeyboardInterrupt | None = None
        while True:
            try:
                await wait_through_cancellation(begun)
                return interrupted
            except KeyboardInterrupt as further:
                # NOSILENT: the filing goes on, and the caller raises this once it has ended.
                interrupted = interrupted or further

    def _file(self) -> None:
        try:
            unfiled = self._work()
        except Exception as exc:
            contain(
                exc,
                log=log,
                what="a cancelled comparison's runs could not be filed; a run again starts a new comparison",
                level="error",
            )
            unfiled = f"{type(exc).__name__}: {exc}"
        atexit.unregister(self._cut_short)
        if unfiled is not None:
            self._say(unfiled)

    def _cut_short(self) -> None:
        self._say("the process ended first")

    def _say(self, why: str) -> None:
        sys.stderr.write(
            f"Interrupted: the comparison was not filed ({one_line(why)}): run again, it does not count what this launch "
            "ran, and may run cells you have already seen.\n"
        )


async def launch_arms(
    cases: Sequence[Mapping[str, Any]],
    arms: Sequence[CallableArm],
    scorers: Sequence[Scorer] = (),
    *,
    scope_id: str,
    host: EvalHost,
    template_name: str,
    expected: ExpectedLabel | None = None,
    label_field: str | None = None,
    judge: Judge | None = None,
    intent: str | None = None,
    world: World | None = None,
    goal_checks: Sequence[str] = (),
    claims: Claims | None = None,
    k: int = DEFAULT_LAUNCH_K_RUNS,
    max_cost_usd: float | None = None,
    cell_timeout_s: float | None = None,
    fields: Sequence[str] = (),
    subject: str | None = None,
    margins: Mapping[str, float] | None = None,
    measure_latency: bool = False,
    earlier: EarlierComparison | None = None,
    control_index: int = 0,
    said: str | None = None,
    on_cancel: Callable[[Launched], None] | None = None,
    written_in: Sequence[str] = (),
) -> Launched:
    """Run every arm over every case ``k`` times as ONE launch, and summarise each arm's run, in arm order.

    **Continuing a comparison.** With ``earlier``, the comparison the quick path filed last under this eval's name
    (:func:`~threetears.evals.quick.continuation.earlier_comparison`), the launch continues it where it is the same
    comparison: the same arms (``control_index`` the control), the same repeats, and every case it ran still at its
    place, unedited, with the same rubric, intent and goal checks over them. Then only the cells no launch recorded
    run, into its case set: each case a launch of it that stopped or was cancelled left short on some arm or repeat
    (:attr:`~threetears.evals.quick.continuation.EarlierComparison.unfinished`), its recorded cells counted as done so
    only its missing ones run, then the cases appended; and each arm reads its earlier runs with its new one. A
    recorded cell is never run again, so every result a stopped launch observed counts. A new run whose variant key, measurement
    context or graders' declarations differ from its arm's earlier runs is archived, and every case runs again. Where
    it is not the same comparison, every case runs, and :attr:`Launched.said` names what changed. ``said`` is a
    sentence the caller found already (a design that changed), which the launch keeps.

    The arms share the template, the case set, the host and the launch: one launch group, every arm's run prepared
    (every refusal made) before any starts, and all of them started together
    (:func:`~threetears.evals.run.launch_as_group`) — so a comparison's arms share one launch, and a refusal
    on the last arm leaves none run. Each arm is its own :func:`~threetears.evals.run.start_run` call into that group,
    because ``start_run`` launches every run it starts at one set of overlays and the arms of a factorial differ in
    theirs.

    :param cases: The cases, each a JSON object. Its reserved keys (:data:`RESERVED_CASE_KEYS`) are read and withheld:
        ``id`` names it in its results, its errors and on the report's page (a case with none is called by its
        position, from ``0``, and numbered on the page),
        ``stratum`` is the kind of case it is, stored as its test case's stratum so the summary reads every
        measure again per stratum, and ``world`` is its starting state on a world with state.
    :param arms: The arms, distinct — no two at one model and one level of every lever — which the caller holds.
    :param scorers: The function graders, each reported as a measure named by its ``__name__``.
    :param scope_id: The scope the template, cases and runs are stored in.
    :param host: Where to run and store: it declares a measure for every scorer, the callable kinds' contracts and the
        world (:func:`callable_host`).
    :param template_name: The template's name, as a listing of templates shows it.
    :param expected: Declares the runner a classifier: called once per case, it returns the label a correct answer
        gives. Each cell then lands ``match`` and ``confusion_cell``.
    :param label_field: The field of the answer a classifier's label is read from; ``None`` reads the answer itself.
    :param judge: The judge every arm's answers are graded by — one, so no difference between arms is one of judging.
    :param intent: What every case asks, which a judge reads; ``None`` takes the first line of the runners' docstring.
    :param world: The world every arm's agent acts on, or ``None``.
    :param goal_checks: Goal-state checks over a world with state, each reported as passed or failed per cell.
    :param claims: The claims grader every arm's answers are graded by, on the judge's model, or ``None``. Its
        criterion is the template's, so it is part of what the case set's id digests.
    :param k: Repeats per case, per arm.
    :param max_cost_usd: The most each arm's run may spend, in US dollars; ``None`` runs uncapped, which every summary
        states.
    :param cell_timeout_s: The most one cell of any arm may take, in seconds, stored on every arm's run; ``None`` for the
        engine's default. It moves no arm's identity, so it does not keep a comparison from continuing ``earlier``.
    :param fields: The fields the graders read off each answer, by name, for each result to record whether its answer
        carried them.
    :param subject: The subject every arm's run shares (a comparison's: its arms are variants of one subject, so the
        frontier and history rank them together); ``None`` makes each run's subject its arm's name, else its
        model.
    :param margins: Run-scoped margins on core rate measures (``{"accuracy": 0.05}``), declared on every arm's run.
    :param measure_latency: Declare latency under test: the cases run one at a time.
    :param on_cancel: Handed what the runs recorded (:attr:`Launched.cancelled` set) when a cancel lands while they
        run, once they are settled cancelled and before the cancel goes on, for the caller to file (a comparison's:
        the results it observed are kept). Called once, on a worker thread, and waited for to its end even through a
        further interrupt (:class:`InterruptedFiling`), and then the cancel that landed is re-raised. One that raises
        is recorded, and said on stderr. ``None`` re-raises the cancel once the runs are settled.
    :param written_in: The caller's files the eval is written in, where what built an arm may stand
        (:func:`~threetears.evals.quick.source.written_in`).
    :return: Each arm's finished run's summary, read back from the store, in arm order.
    :rtype: list[EvalSummary]
    :raises ValueError: The cases, the arms, the graders, the cap or the world refused, each naming why; a host of the
        caller's own declaring no callable-kind contract, or no measure for a scorer.
    :raises ValidationFailedError: The launch refused.
    """
    # Every argument as it was given, read before any other name is bound: a comparison that cannot continue is launched
    # afresh from these, so an argument this function comes to take reaches that launch too.
    given: dict[str, Any] = dict(locals())
    plain_cases = _plain_cases(cases)
    names = _case_names(plain_cases)
    plain_cases, strata = _case_strata(plain_cases, names)
    given_seeds = [case.get(WORLD_KEY) for case in plain_cases] if any(WORLD_KEY in c for c in plain_cases) else None
    # What the runner, every grader and the judge are handed: the case less what names, sorts and seeds it.
    addressed = [{key: value for key, value in case.items() if key != WORLD_KEY} for case in plain_cases]
    stimulus = [{key: value for key, value in case.items() if key not in RESERVED_CASE_KEYS} for case in plain_cases]
    refuse_an_unusable_cap(max_cost_usd)
    refuse_an_unusable_time_limit(cell_timeout_s)
    goal_checks = list(goal_checks)
    if not scorers and expected is None and judge is None and claims is None and not goal_checks:
        raise ValueError(
            "an eval needs at least one grader — a function, a field name, an expression or a Judge: a run nothing "
            "grades measures nothing"
        )
    _refuse_unnamed_or_repeated(scorers)
    if intent is not None and (not isinstance(intent, str) or not intent.strip()):
        raise ValueError(
            f"an intent is the sentence the judge reads as what each case asks: a non-blank string, not {intent!r}"
        )
    _refuse_a_sync_candidate_handed_tools(arms, why="a world's tools" if world is not None else None)
    labels = None if expected is None else _expected_labels(stimulus, expected, names)
    seeds = _world_seeds(world, given_seeds, goal_checks, host, names)
    _refuse_an_undeclared_callable_contract(host, judged=judge is not None or claims is not None)
    _refuse_undeclared_measures(host, scorers)
    models: list[str] = []
    for arm in arms:
        model = arm.model or arm.default_model
        if model is None:
            model = getattr(arm.candidate, "__name__", None)
            if not model:
                raise ValueError(NO_NAME_FOR_THE_ARM.format(runner=arm.candidate))
        models.append(model)
    graded_by = (
        "the judge and every scorer grade"
        if judge is not None
        else "the claims grader and every scorer grade"
        if claims is not None
        else "every scorer grades"
    )
    template_intent, intent_source = _template_intent(arms, graded_by, intent)
    addressed_intent = template_intent if judge is not None else None
    template_id = _template_id(addressed, labels, judge, seeds, goal_checks, intent=addressed_intent, claims=claims)
    template = EvalTemplate(
        id=template_id,
        scope_id=scope_id,
        name=template_name,
        intent=template_intent,
        candidate_kind=CALLABLE_KIND if judge is None and claims is None else JUDGED_CALLABLE_KIND,
        rubric=list(judge.dims) if judge is not None else [],
        goal_state_checks=goal_checks,
        claim_criteria=[claims.criterion] if claims is not None else [],
        claim_unit_names={claims.name: claims.unit} if claims is not None else {},
    )

    def cases_of(template_id: str) -> list[EvalTestCase]:
        """The cases as the case set ``template_id`` stores them, each at its place."""
        return [
            EvalTestCase(
                id=f"{template_id}-{index}",
                scope_id=scope_id,
                template_id=template_id,
                stratum=None if strata is None else strata[index],
                # The author's own id names the case on the page; a case called by its position gets no name there.
                name=names[index] if "id" in plain_cases[index] else None,
                variation_params=stored_variation(case),
                host_payload=_case_payload(
                    case, None if labels is None else labels[index], None if seeds is None else seeds[index]
                ),
            )
            for index, case in enumerate(stimulus)
        ]

    test_cases = cases_of(template_id)
    # A comparison continued: its case set, its runs read again, and only the cases appended after them run.
    reading: list[tuple[str, ...]] = [() for _ in arms]
    observed: list[StoredCells | None] = [None for _ in arms]
    to_run = test_cases
    keys = [launched_as(arm.arm, model, arm.levers) for arm, model in zip(arms, models, strict=True)]
    # A logged runner's outputs, read once: every cell is served from the reading the runs record.
    logged = {
        id(arm.candidate): await run_blocking(host.blocking_executor, arm.candidate.outputs)
        for arm in arms
        if isinstance(arm.candidate, Log)
    }
    # What each arm is and what grades it, which each run records and a continuation is held to.
    runners, came_through = await run_blocking(
        host.blocking_executor, _what_runs, arms, scorers, judge, claims, world, fields, written_in
    )

    def arm_record(index: int, case_names: Sequence[str]) -> dict[str, Any]:
        """What a run of arm ``index`` over the cases of these names records of its runner."""
        candidate = arms[index].candidate
        return log_record(logged[id(candidate)], case_names, k) if isinstance(candidate, Log) else runners[index]

    since: CodeSince | None = None
    if earlier is not None:
        stored = await run_blocking(host.blocking_executor, host.storage.load_template, earlier.template_id, scope_id)
        changed = (
            "the case set it ran is no longer stored"
            if stored is None
            else await run_blocking(
                host.blocking_executor,
                _what_changed,
                host,
                earlier,
                keys,
                control_index,
                k,
                canonical_json(
                    {
                        "measures": {
                            name: declaration_of(descriptor).model_dump(mode="json")
                            for name in host.profile.measures.names
                            if (descriptor := host.profile.measures.get(name)) is not None
                        },
                        "margins": dict(margins or {}),
                    }
                ),
                cases_of(earlier.template_id),
                names,
                _template_id(
                    addressed[: earlier.first_cases],
                    None if labels is None else labels[: earlier.first_cases],
                    judge,
                    None if seeds is None else seeds[: earlier.first_cases],
                    goal_checks,
                    intent=addressed_intent,
                    claims=claims,
                ),
            )
        )
        called = [_arm_called(arm, model) for arm, model in zip(arms, models, strict=True)]
        other = None
        if changed is None:
            # Each earlier run's cases are this launch's, each at its place, so a log is read for that run's cases.
            named = {case.id: name for case, name in zip(cases_of(earlier.template_id), names, strict=True)}
            other = runners_changed(
                earlier,
                {
                    key: (
                        called[index],
                        [arm_record(index, [named[case] for case in held]) for held in earlier.arms[key].cases],
                    )
                    for index, key in enumerate(keys)
                },
                came_through,
            )
        if other is not None:
            said = other
        elif changed is not None or stored is None:
            said = new_comparison_sentence(changed or "the case set it ran is no longer stored")
        else:
            since = code_since(
                earlier,
                {key: (called[index], runners[index]) for index, key in enumerate(keys)},
                came_through,
                len(test_cases),
            )
            template, template_id = stored, earlier.template_id
            test_cases = cases_of(template_id)
            # The cases a launch that stopped left short on some arm or repeat, then the cases appended: each runs
            # only the cells no launch recorded, and a recorded cell is read as it ran and never run again.
            unfinished = set(earlier.unfinished)
            held = len(earlier.case_ids)
            to_run = [case for case in test_cases[:held] if case.id in unfinished] + test_cases[held:]
            reading = [earlier.arms[key].run_ids for key in keys]
            observed = await run_blocking(
                host.blocking_executor,
                _recorded_cells,
                host,
                reading,
                {case.id for case in to_run},
                scope_id,
            )
    if world is not None and world.stateful:
        # The authoring gate itself, before anything is stored or run: the grammar, the paths, a string match
        # over model prose, a text comparison over a call parameter its schema does not close, and calls or
        # firings the world cannot produce. A quick run is authored here, so it is held to what authoring holds.
        try:
            refuse_unsupplied_world(template, profile=host.profile)
        except ValidationFailedError as refused:
            raise ValueError(str(refused)) from refused
    if judge is not None:
        # The judge declaration's gate, as authoring holds a host's template to it: a dimension a Judge built is
        # declared built-in, and one handed in declaring "configured" needs its config in the store this call uses.
        try:
            await run_blocking(
                host.blocking_executor,
                refuse_undeclared_judges,
                template,
                active_judge_config_in(host.storage, scope_id),
            )
        except ValidationFailedError as refused:
            raise ValueError(str(refused)) from refused
    continuing = any(reading)
    if continuing:
        # The template is the comparison's, stored when it first ran; only the cases appended after it are new.
        await run_blocking(host.blocking_executor, _save_cases_unless_unchanged, host, to_run)
    else:
        await run_blocking(host.blocking_executor, _save_unless_unchanged, host, template, test_cases)
    if judge is not None and judge.examples:
        await run_blocking(host.blocking_executor, _seed_judge_examples, host, template, judge, expected)
    # Each scorer's declared range, which every score it returns is held to: the bounded tests read it as a fact. A
    # check's 0 to 1 is not a range declared on it: the kind holds a check to 0 or 1 itself
    # (:func:`~threetears.evals.quick.graders.declares_a_check`).
    ranges = {
        scorer: descriptor.value_range
        for scorer in map(_scorer_name, scorers)
        if (descriptor := host.profile.measures.get(scorer)) is not None
        and descriptor.value_range is not None
        and not descriptor.pass_fail
    }
    recording = None if world is None or world.recording is None else ToolRecording(world.recording)
    if recording is not None:
        recording.begin()
    case_of = {test_case.id: name for test_case, name in zip(test_cases, names, strict=True)}
    # Each case's index in the list every arm's run stores as its `test_case_ids` (these cases, in this order), which
    # an error line names a case given no id by.
    positions = {test_case.id: index for index, test_case in enumerate(test_cases)}
    run_names = [case_of[case.id] for case in to_run]
    wired = [
        _WiredArm(
            model=model,
            levers=dict(arm.levers or {}),
            kind_factory=_logged_kind_factory(
                arm.candidate,
                logged[id(arm.candidate)],
                case_of,
                scorers,
                classifies=labels is not None,
                label_field=label_field,
                judge=judge,
                ranges=ranges,
                positions=positions,
                claims=claims,
                fields=fields,
            )
            if isinstance(arm.candidate, Log)
            else _kind_factory(
                arm.candidate,
                scorers,
                classifies=labels is not None,
                label_field=label_field,
                judge=judge,
                world=world,
                recording=recording,
                ranges=ranges,
                positions=positions,
                claims=claims,
                fields=fields,
            ),
            arm=arm.arm,
            shared_subject=subject,
            named=arm.model is not None,
            observed=done,
            ran={"runner": arm_record(index, run_names), "graded_by": came_through},
        )
        for index, (arm, model, done) in enumerate(zip(arms, models, observed, strict=True))
    ]
    preparing: list[_WiredArm] = []
    launch_host = _launch_host(
        host,
        wired,
        to_run,
        judge,
        world,
        max_cost_usd=max_cost_usd,
        cell_timeout_s=cell_timeout_s,
        preparing=preparing,
        claims=claims,
    )

    # The order the bet reads, committed before any answer: the earlier launches' cases where they stand, and this
    # launch's new cases shuffled once and appended. Every arm plays this launch's cases case by case in it.
    running = {case.id for case in to_run}
    committed = [
        case
        for case in committed_order(
            template_id, [*(earlier.launches if continuing and earlier is not None else ()), [c.id for c in to_run]]
        )
        if case in running
    ]

    async def form() -> tuple[LaunchGroup, None]:
        # Every arm's model is a candidate of the launch, which is what its judge is chosen against.
        group = LaunchGroup(candidate_models=list(dict.fromkeys(models)), group_id=str(launch_host.ids()))
        group.play_cases_in(committed)
        launched_in.append(group)
        return group, None

    async def prepare(group: LaunchGroup, _formed: None) -> list[EvalRun]:
        prepared: list[EvalRun] = []
        for arm, wired_arm, model in zip(arms, wired, models, strict=True):
            # A launch into this group prepares its one run inside the call, so the launcher wires this arm.
            preparing[:] = [wired_arm]
            prepared += await start_run(
                launch_host,
                template_id=template_id,
                subject_id=wired_arm.subject,
                models=[] if wired_arm.requested_model is None else [wired_arm.requested_model],
                k_runs=k,
                scope_id=scope_id,
                judge_model=judge.model if judge is not None else claims.model if claims is not None else None,
                overlays=dict(arm.levers) if arm.levers else None,
                max_cost_usd=max_cost_usd,
                cell_timeout_s=cell_timeout_s,
                launch_group=group,
                margins=margins,
                measure_latency=measure_latency,
            )
        preparing.clear()
        return prepared

    runs: list[EvalRun] = []
    launched_in: list[LaunchGroup] = []

    def read(*, cancelled: bool) -> Launched:
        """Each arm read over every run it reads, as :class:`Launched` says, ``cancelled`` where a cancel landed. Reads each
        run and its results back from the store, so it is called off the loop."""
        by_id = {test_case.id: name for test_case, name in zip(test_cases, names, strict=True)}
        read_runs = [(*held, *((runs[index].id,) if runs else ())) for index, held in enumerate(reading)]

        def summarized() -> list[EvalSummary]:
            return [
                _with_case_results(
                    host,
                    _ended_as_newest(host, summarize_runs(host, run_ids, scope_id, case_names=by_id), run_ids, scope_id)
                    if len(run_ids) > 1
                    else summarize_runs(host, run_ids, scope_id, case_names=by_id),
                    run_ids,
                    test_cases,
                    names,
                    behavior="classify" if expected is not None else "score",
                )
                for run_ids in read_runs
            ]

        def redrawn() -> RedrawnCells:
            # Over every run read, this launch's included, so the print says the count the comparison's page says.
            return redrawn_cells(
                [
                    result
                    for run_ids in read_runs
                    for run_id in run_ids
                    for result in list_results(host.storage, run_id, scope_id)
                ]
            )

        summaries = summarized()
        cells_again = redrawn() if continuing else RedrawnCells()
        # What a candidate that did nothing would pass, from each case's own starting state: a quick world's template
        # names no controls, so every check is unproven, and this is the baseline its pass rate is read against.
        idle = (
            world.did_nothing_passes(goal_checks, [(seeds[i], tc.variation_params) for i, tc in enumerate(test_cases)])
            if world is not None and seeds is not None and goal_checks
            else None
        )
        # The store keeps the intent but not where it came from; a judged run's summary carries both.
        return Launched(
            summaries=[
                _with_baseline(summary, idle, len(test_cases), intent_source).model_copy(update={"arm": arm.arm})
                for summary, arm in zip(summaries, arms, strict=True)
            ],
            run_ids=read_runs,
            launched=[run.id for run in runs],
            continued=continuing,
            code_since=since if continuing else None,
            cancelled=cancelled,
            said=(
                continued_sentence(
                    len(test_cases) - len(to_run),
                    len(to_run),
                    unreached=len(earlier.unrun) if earlier is not None else 0,
                    incomplete=earlier.incomplete if earlier is not None else 0,
                    redrawn=cells_again,
                )
                if continuing
                else said
            ),
        )

    def differs() -> bool:
        """Whether a continuation's new runs read otherwise than their arms' earlier runs; where they do, they are
        archived. Each new run must be its arm's earlier runs measured alike: the same variant, the same measurement
        context (the graders' and the judge's definitions among it) and the same graders' declarations. Reads and writes
        the store, so it is called off the loop."""
        if not (continuing and earlier is not None and runs):
            return False
        found = _reads_otherwise(host, earlier, keys, runs, scope_id)
        if found:
            _archive_run_ids(host, [run.id for run in runs], scope_id)
        return found

    async def drain(group: LaunchGroup | None, run_ids: list[str]) -> KeyboardInterrupt | None:
        """Let the runs' running cells finish and record, starting none, then settle every run; a cancel landing
        meanwhile (a second interrupt) cuts the cells still running at once, each recorded cut (termination
        ``cancelled``), which a continuation runs again. The engine's one interrupt rule
        (:func:`~threetears.evals.kernel.offload.drain_then_cut`), which a launch's job and a foreground wait keep too.

        :return: The ``KeyboardInterrupt`` that cut the cells, where a second Ctrl+C arrived in this task; ``None``
            otherwise.
        """
        manager = launch_host.job_manager

        def ask() -> None:
            # Each run's first cancel, which the job manager reads as a drain (each run is its group's member), so a
            # further one cuts.
            for run_id in run_ids:
                manager.cancel_job(run_id)
            if group is not None:
                running = group.stop_starting()
                said = f"{running} cell{'s' if running != 1 else ''}" if running else "the cells"
                sys.stderr.write(f"Interrupted: finishing {said} in flight; interrupt again to stop now.\n")

        def cut_now() -> None:
            for run_id in run_ids:
                manager.cut_job(run_id, reason="interrupted twice: the cells running were cut")

        return await drain_then_cut(
            ask,
            cut_now,
            [
                (lambda: manager.wait_for(run_ids), "an interrupted comparison's wait for its runs failed"),
                # Nothing is left running or pending behind the call.
                (manager.shutdown, "an interrupted comparison's shutdown of its runs failed"),
            ],
        )

    def file_cancelled(deliver: Callable[[Launched], None]) -> str | None:
        """Hand what the cancelled runs recorded to ``deliver``, unless they were archived: then they are another
        comparison's, nothing is left to keep, and this returns why they were not filed."""
        if differs():
            return "an arm's levers, a grader's declaration or the judge changed since the comparison it continued"
        deliver(read(cancelled=True))
        return None

    if to_run:
        runs = await launch_as_group(
            launch_host,
            len(arms),
            settings=launch_host.settings(),
            form=form,
            prepare=prepare,
            event="eval.quick",
        )
        try:
            await launch_host.job_manager.wait_for([run.id for run in runs])
        except asyncio.CancelledError as first:
            # This call owns the runs it started: cancelled, it settles them as cancelled rather than leaving pending
            # ones behind in a store that outlives it. A comparison's first interrupt drains (it is bounded: each cell
            # by its own deadline, and a second interrupt cuts): no further cell starts, the cells
            # running finish and are recorded (their answers were being drawn, and cutting a slow one to draw it
            # afresh would lean the bet toward fast answers), and each run ends cancelled. A second cuts at once.
            # A comparison's caller then files them, so what they recorded is kept and a run again runs only the
            # cells they never recorded; the cancel that landed first is the one re-raised, or a second Ctrl+C after it.
            if on_cancel is None:
                # Not a comparison: no bet reads it, so the cancel cuts at once.
                await launch_host.job_manager.shutdown()
                raise
            second = await drain(launched_in[0] if launched_in else None, [run.id for run in runs])
            # Filed once, to its end, whatever interrupt lands meanwhile, or said on stderr not to have been.
            filing = InterruptedFiling(partial(file_cancelled, on_cancel))
            second = await filing.to_its_end(host.blocking_executor) or second
            if second is not None:
                # The second Ctrl+C is the interrupt the person gave, so it is the one raised, after the first cancel:
                # a host not under ``asyncio.run``'s handler, which would read a cancel as its own, still gets it.
                raise second from first
            raise
    if await run_blocking(host.blocking_executor, differs):
        # The comparison cannot continue: the new runs are archived, and every case runs as a new comparison.
        afresh = new_comparison_sentence("an arm's levers, a grader's declaration or the judge changed")
        return await launch_arms(**{**given, "earlier": None, "said": afresh})
    return await run_blocking(host.blocking_executor, partial(read, cancelled=False))


def _ended_as_newest(host: EvalHost, pooled: EvalSummary, run_ids: Sequence[str], scope_id: str) -> EvalSummary:
    """A continued comparison's arm over every launch of it, as it stands: its results every run's together, its ending
    its newest run's, and its cases each once.

    A launch of it that stopped or was cancelled was taken up by the launches after it, which ran every cell it never
    recorded (:func:`~threetears.evals.analysis.bundle.trials.taken_up`, which the campaign's page reads alike), so the
    arm ends as its newest run ends: completed once that run completed, and stopped while it is stopped. A case a
    launch left short is in a later run's cases too, and counts once.

    :param host: The host whose store holds the runs.
    :param pooled: The arm's runs summarised as one (:func:`~threetears.evals.analysis.summary.summarize_runs`).
    :param run_ids: Its runs, oldest first.
    :param scope_id: The scope they live in.
    :return: The summary.
    """
    newest = summarize_run(host, run_ids[-1], scope_id)
    cases: dict[str, None] = {}
    for run_id in run_ids:
        run = host.storage.load_eval_run(run_id, scope_id)
        cases.update(dict.fromkeys(run.test_case_ids if run is not None else ()))
    return pooled.model_copy(
        update={"status": newest.status, "stopped_because": newest.stopped_because, "n_cases": len(cases)}
    )


def _with_case_results(
    host: EvalHost,
    summary: EvalSummary,
    run_ids: Sequence[str],
    test_cases: list[EvalTestCase],
    names: list[str],
    *,
    behavior: str,
) -> EvalSummary:
    """The summary carrying every result read for a person, so they outlive the store the run was in.

    Kept on the summary, a value, rather than by keeping the store alive behind it: the default store is the
    call's own and in memory, and a summary that held it would hold every run, trace and template of it for
    as long as anyone kept the summary, and could not be serialised. What a person reads of a result is small
    — the case, the answer, the grades and the reasons — so it is copied out here, once, as the store has it.
    """
    order = {test_case.id: index for index, test_case in enumerate(test_cases)}
    stored = sorted(
        (result for run_id in run_ids for result in list_results(host.storage, run_id, summary.scope_id)),
        key=lambda result: (order.get(result.test_case_id, len(order)), result.k_iteration),
    )
    payloads = {test_case.id: test_case.host_payload for test_case in test_cases}
    strata = {test_case.id: test_case.stratum for test_case in test_cases}
    # Each result's state and its misses are read as the page reads its trials: the measures described as the host
    # declares them, so the console's count of cases passed is the page's.
    catalog = measure_catalog_of(stored, host.profile.measures)
    threshold = host.profile.bars.pass_threshold(behavior)
    case_results = []
    for result in stored:
        payload = payloads.get(result.test_case_id, {})
        index = order.get(result.test_case_id)
        trace = get_result_trace(host.storage, result) if result.has_trace else None
        case_results.append(
            CaseResult.of(
                result,
                case=names[index] if index is not None else result.test_case_id,
                given=payload.get(_CASE_KEY),
                expected=payload.get(_EXPECTED_KEY),
                fields_present=_fields_present(result),
                answer=_stored_answer(trace.trace if trace is not None else []),
                stratum=strata.get(result.test_case_id),
                catalog=catalog,
                rubric_threshold=threshold,
            )
        )
    return summary.model_copy(update={"case_results": case_results})


def _fields_present(result: EvalResult) -> dict[str, bool] | None:
    """Whether the answer held each graded field, as its cell recorded it (:data:`_FIELDS_PRESENT_KEY`); ``None`` for a
    result that recorded none."""
    held = (result.kind_payload or {}).get(_FIELDS_PRESENT_KEY)
    return {name: bool(carried) for name, carried in held.items()} if isinstance(held, dict) else None


def _stored_answer(trace: list[dict[str, Any]]) -> Any:
    """The answer a cell stored (:func:`_as_stored`): its value, or the ``repr`` JSON could not hold; ``None`` for none."""
    if len(trace) != 1:
        return None
    (stored,) = trace
    return stored.get("value", stored.get("repr"))


def _with_baseline(
    summary: EvalSummary, idle: Mapping[str, int] | None, cases: int, intent_source: str | None
) -> EvalSummary:
    """The summary with the intent's source, and each goal check's do-nothing baseline where there is one."""
    update: dict[str, Any] = {}
    if summary.intent is not None:
        update["intent_source"] = intent_source
    if idle is not None:
        update["goal_checks"] = [
            goal.model_copy(update={"did_nothing_passed": idle[goal.check], "did_nothing_cases": cases})
            if goal.check in idle
            else goal
            for goal in summary.goal_checks
        ]
    return summary.model_copy(update=update) if update else summary


__all__ = [
    "ARM_LEVER",
    "CALLABLE_HOST_ID",
    "CALLABLE_KIND",
    "CALLABLE_KIND_CONTRACT",
    "CALLABLE_UNSEATED",
    "JUDGED_CALLABLE_KIND",
    "JUDGED_CALLABLE_KIND_CONTRACT",
    "JUDGED_CALLABLE_UNSEATED",
    "RESERVED_CASE_KEYS",
    "SHARED_ARM_MODEL",
    "STRATUM_KEY",
    "WORLD_KEY",
    "CallableArm",
    "CallableKind",
    "Candidate",
    "ExpectedLabel",
    "InterruptedFiling",
    "NO_NAME_FOR_THE_ARM",
    "Scorer",
    "callable_host",
    "callable_kind",
    "callable_kind_contracts",
    "grade_judge_examples",
    "launch_arms",
    "launched_as_run",
    "refuse_an_unusable_cap",
    "refuse_an_unusable_time_limit",
    "refuse_unusable_guardrails",
    "refuse_unusable_margins",
    "scorer_measure",
]
