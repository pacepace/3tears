"""The jobs conformance kit over the package's whole catalogue, and the kit catching what it exists to catch.

No transport call waits on a model: every action's call makes no completion request, and every spend action's
happy path returns ``JobsStarted`` and its job makes at least one. The kit (:mod:`threetears.evals.testing`) is run
over every engine action here, on a judged host whose client factory it guards; and against host actions built to
break it — one that calls its model in the call, one whose happy path never reaches its work — to show it is not
green by construction.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

import pytest

from threetears.evals.actions import Action, Caller, ConformanceStage, eval_catalogue
from threetears.evals.ops import JobsStarted, OpsHost, await_job, job_poll, start_action_job
from pydantic import Field

from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.template_content import template_edited_since
from threetears.evals.schema import WebSearchResult
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.storage import DocTypeRoute, InMemoryDocumentStore, RoutedDocumentStore
from threetears.evals.testing import (
    CompletionGuard,
    JobsConformanceCase,
    JobsConformanceHost,
    JobsConformanceFailure,
    jobs_conformance_cases,
)
from packages.evals.tests.jobs_conformance_support import CONFORMANCE_SCOPE, conformance_host
from packages.evals.tests.off_loop import off_loop


class _DraftParams(EvalBaseModel):
    """A host action's parameters."""

    subject_area: str = Field(default="tone", description="What the rubric is to measure.")


class _Draft(EvalBaseModel):
    """What a drafting host action produces."""

    text: str = Field(description="The draft.")


async def _draft_in_job(host: OpsHost, caller: Caller, params: _DraftParams) -> JobsStarted:
    """A conforming host action: refuses and prices nothing here, and drafts with a model in its job."""
    clients = host.eval_host.completion_clients("a draft")

    async def draft() -> _Draft:
        client = clients("proposer", None)
        completion = await client.generate(system="Draft a rubric.", user=params.subject_area)
        await client.aclose()
        return _Draft(text=str(completion.content))

    return await start_action_job(
        host, caller.scope_id, action="rubric_propose", run=draft, label=params.subject_area, budget_s=60.0
    )


async def _draft_in_call(host: OpsHost, caller: Caller, params: _DraftParams) -> JobsStarted:
    """A non-conforming host action: it drafts with its model in the call, then starts a job to look like one."""
    client = host.eval_host.completion_clients("a draft")("proposer", None)
    completion = await client.generate(system="Draft a rubric.", user=params.subject_area)

    async def keep() -> _Draft:
        return _Draft(text=str(completion.content))

    return await start_action_job(host, caller.scope_id, action="rubric_propose", run=keep, budget_s=60.0)


async def _waits_on_its_job(host: OpsHost, caller: Caller, params: _DraftParams) -> JobsStarted:
    """A non-conforming host action: it drafts in a job, then waits for the job before returning."""
    started = await _draft_in_job(host, caller, params)
    await await_job(host, started, caller.scope_id)
    return started


async def _nothing_in_job(host: OpsHost, caller: Caller, params: _DraftParams) -> JobsStarted:
    """A host action whose job makes no request on the parameters its happy path names."""

    async def nothing() -> _Draft:
        return _Draft(text="")

    return await start_action_job(host, caller.scope_id, action="rubric_propose", run=nothing, budget_s=60.0)


async def _topic(_stage: ConformanceStage) -> Mapping[str, Any]:
    return {"subject_area": "tone"}


def _host_action(handler: Any) -> Action:
    return Action(
        name="rubric_propose",
        summary="Draft a rubric for a person to review, as a job.",
        workflow="Curate",
        permission="spend",
        params=_DraftParams,
        result=JobsStarted,
        handler=handler,
        example={"subject_area": "tone"},
        long_running=True,
        happy_path=_topic,
    )


def _cases(handler: Any, *, call_return_timeout_s: float = 10.0) -> dict[str, JobsConformanceCase]:
    catalogue = eval_catalogue((_host_action(handler),))
    cases = jobs_conformance_cases(catalogue, job_timeout_s=10.0, call_return_timeout_s=call_return_timeout_s)
    return {case.name: case for case in cases}


@pytest.mark.parametrize(
    "case", jobs_conformance_cases(eval_catalogue(), job_timeout_s=30.0), ids=lambda case: case.name
)
async def test_every_engine_action_keeps_the_job_rule(case: JobsConformanceCase) -> None:
    if (not_applicable := await case.check(conformance_host)) is not None:
        pytest.skip(not_applicable)


@pytest.mark.parametrize("name", ["result_regrade_claims", "claim_read_repeat", "claim_recheck"])
async def test_a_happy_path_s_copy_of_a_run_that_refused_a_goal_check_reads_as_unedited(name: str) -> None:
    """The copy's template keeps the check the sample's launch refused, as the sample's own does."""
    refused = 'intersects(["eu"], variation.p)'
    built: list[JobsConformanceHost] = []

    def build(guard: CompletionGuard) -> JobsConformanceHost:
        host = conformance_host(guard)
        storage = host.host.eval_host.storage
        template = off_loop(storage.load_template, host.sample.template_id, CONFORMANCE_SCOPE)
        assert template is not None
        off_loop(storage.save_template, template.model_copy(update={"goal_state_checks": [refused]}))
        built.append(host)
        return host

    (case,) = [
        case
        for case in jobs_conformance_cases(eval_catalogue(), job_timeout_s=30.0)
        if case.name == f"{name}.happy_path"
    ]
    assert await case.check(build) is None

    (host,) = built
    storage = host.host.eval_host.storage
    runs = off_loop(storage.query_eval_runs, CONFORMANCE_SCOPE)
    assert len(runs) == 2 and all(list(run.refused_goal_checks or {}) == [refused] for run in runs)
    for run in runs:
        assert run.template_id is not None
        template = off_loop(storage.load_template, run.template_id, CONFORMANCE_SCOPE)
        assert template is not None and not template_edited_since(template, run)


@pytest.mark.parametrize("name", ["result_regrade_claims", "claim_read_repeat", "claim_recheck"])
async def test_a_happy_path_s_copy_of_a_run_launched_in_a_filled_in_world_reads_as_unedited(name: str) -> None:
    """A host may fill its world's defaults in as it launches, so its run froze a world, and a digest, its stored
    template never states. Flips if a happy path's copy of such a run is stamped with a digest of the stored template
    alone: the copy then reads as edited and the action under test is refused."""
    filled = {"session": {"turn_number": 1}}
    built: list[JobsConformanceHost] = []

    def build(guard: CompletionGuard) -> JobsConformanceHost:
        host = conformance_host(guard, fills_world=filled)
        built.append(host)
        return host

    (case,) = [
        case
        for case in jobs_conformance_cases(eval_catalogue(), job_timeout_s=30.0)
        if case.name == f"{name}.happy_path"
    ]
    assert await case.check(build) is None

    (host,) = built
    storage = host.host.eval_host.storage
    runs = off_loop(storage.query_eval_runs, CONFORMANCE_SCOPE)
    assert len(runs) == 2 and all(run.resolved_world_seed.get("session") == filled["session"] for run in runs)
    for run in runs:
        assert run.template_id is not None
        template = off_loop(storage.load_template, run.template_id, CONFORMANCE_SCOPE)
        assert template is not None and template.world_seed.namespaces.get("session") is None
        assert not template_edited_since(template, run)


def _recheck_happy_path() -> JobsConformanceCase:
    (case,) = [
        case
        for case in jobs_conformance_cases(eval_catalogue(), job_timeout_s=30.0)
        if case.name == "claim_recheck.happy_path"
    ]
    return case


async def test_the_recheck_happy_path_is_not_applicable_on_a_host_with_no_search_port() -> None:
    def portless(guard: CompletionGuard) -> JobsConformanceHost:
        return conformance_host(guard, web_search=None)

    reason = await _recheck_happy_path().check(portless)

    assert reason is not None and "host has no web_search port" in reason, reason


# parity-with: threetears.evals.schema.web_search.WebSearch
@dataclasses.dataclass
class _UnpricedSearch:
    """A search port that cannot say what a search costs."""

    identity: str = "unpriced-search"

    async def search(self, query: str) -> WebSearchResult:
        raise AssertionError(f"an unpriced port is never searched: {query}")

    def price_ceiling(self) -> float | None:
        return None


async def test_the_recheck_happy_path_fails_when_the_host_wires_a_port_the_recheck_refuses() -> None:
    def unpriced(guard: CompletionGuard) -> JobsConformanceHost:
        return conformance_host(guard, web_search=_UnpricedSearch)

    with pytest.raises(JobsConformanceFailure, match="cannot be priced"):
        await _recheck_happy_path().check(unpriced)


def _placing(families: Mapping[str, str]) -> Any:
    """The conformance host, its ops host reading a model's family from ``families`` (anything else unplaced)."""

    def build(guard: CompletionGuard) -> JobsConformanceHost:
        built = conformance_host(guard)
        return dataclasses.replace(built, host=dataclasses.replace(built.host, model_family=families.get))

    return build


def _pairwise_happy_path() -> JobsConformanceCase:
    (case,) = [
        case
        for case in jobs_conformance_cases(eval_catalogue(), job_timeout_s=30.0)
        if case.name == "writer_pairwise.happy_path"
    ]
    return case


async def test_the_pairwise_happy_path_passes_on_a_host_placing_its_sample_judge_in_its_candidates_family() -> None:
    """The sample's judge shares its candidate's family, as a Claude judge on a Claude candidate does outside the
    writer: the kit scores its pair by the sample's second judge, of another family, and the case passes."""
    families = {
        "candidate-a": "first",
        "candidate-a (paired)": "first",
        "judge/first": "first",
        "judge/second": "other",
    }
    await _pairwise_happy_path().check(_placing(families))


async def test_the_pairwise_happy_path_names_the_sample_field_when_both_judges_share_the_candidates_family() -> None:
    families = {"candidate-a": "first", "judge/first": "first", "judge/second": "first"}
    with pytest.raises(ValidationFailedError, match="second judge of another family") as refused:
        await _pairwise_happy_path().check(_placing(families))
    assert "second_judge_model" in refused.value.remedy


def test_every_engine_spend_action_has_a_happy_path_case() -> None:
    names = {case.name for case in jobs_conformance_cases(eval_catalogue())}
    spend = {action.name for action in eval_catalogue().actions if action.permission == "spend"}
    assert spend == {
        "run_launch",
        "sweep_launch",
        "job_resume",
        "analysis_generate",
        "judge_second",
        "judge_repeat",
        "judge_drift_check",
        "judge_temperature",
        "writer_pairwise",
        "blind_read_review",
        "claim_read_repeat",
        "result_regrade_claims",
        "claim_recheck",
    }
    assert {f"{name}.happy_path" for name in spend} <= names
    assert all(action.long_running for action in eval_catalogue().actions if action.permission == "spend")


async def test_a_conforming_host_action_passes_and_its_job_returns_its_draft() -> None:
    cases = _cases(_draft_in_job)
    await cases["rubric_propose.call"].check(conformance_host)
    await cases["rubric_propose.happy_path"].check(conformance_host)

    built = off_loop(conformance_host, CompletionGuard())
    started = await _draft_in_job(built.host, built.caller, _DraftParams())
    (job,) = started.jobs
    assert job.job_id.startswith("action:") and job.kind == "action"
    while not (status := await job_poll(built.host, job.job_id, CONFORMANCE_SCOPE)).done:
        pass
    assert status.state == "completed" and status.result == {"text": "{}"}


@pytest.mark.expect_contained(
    AssertionError, why="the test drives a misbehaving action whose example call raises the kit's own assertion"
)
async def test_the_kit_catches_a_spend_action_that_calls_its_model_in_the_call() -> None:
    cases = _cases(_draft_in_call)

    with pytest.raises(JobsConformanceFailure, match="its call made a completion request"):
        await cases["rubric_propose.happy_path"].check(conformance_host)
    with pytest.raises(JobsConformanceFailure, match="its example call made a proposer request"):
        await cases["rubric_propose.call"].check(conformance_host)


@pytest.mark.expect_contained(
    AssertionError, why="the test drives a misbehaving action whose example call raises the kit's own assertion"
)
async def test_the_call_case_names_how_a_call_that_made_a_request_then_ended() -> None:
    """The guard refuses the request inside the call; that refusal is named beside the failure, not dropped."""
    cases = _cases(_draft_in_call)

    with pytest.raises(
        JobsConformanceFailure, match=r"proposer request to proposer/default \(it then raised Completion"
    ):
        await cases["rubric_propose.call"].check(conformance_host)


@pytest.mark.expect_contained(
    AssertionError, why="the test drives a misbehaving action whose example call raises the kit's own assertion"
)
async def test_the_kit_catches_a_handler_that_waits_on_its_own_job() -> None:
    """It makes no request in its call and returns JobsStarted — and still holds the call until its model answers."""
    cases = _cases(_waits_on_its_job, call_return_timeout_s=0.2)

    with pytest.raises(JobsConformanceFailure, match="its call waited on its own job's model work"):
        await cases["rubric_propose.happy_path"].check(conformance_host)
    with pytest.raises(JobsConformanceFailure, match="its call waited on its own job's model work"):
        await cases["rubric_propose.call"].check(conformance_host)


async def test_the_kit_catches_a_vacuous_happy_path() -> None:
    cases = _cases(_nothing_in_job)

    await cases["rubric_propose.call"].check(conformance_host)
    with pytest.raises(JobsConformanceFailure, match="vacuous"):
        await cases["rubric_propose.happy_path"].check(conformance_host)


async def test_the_kit_catches_a_call_that_does_not_return_jobs_started() -> None:
    async def answers_in_call(host: OpsHost, caller: Caller, params: _DraftParams) -> JobsStarted:
        return "a draft"  # type: ignore[return-value]

    with pytest.raises(JobsConformanceFailure, match="returned str, not JobsStarted"):
        await _cases(answers_in_call)["rubric_propose.happy_path"].check(conformance_host)


def test_a_spend_action_without_a_happy_path_is_refused_where_it_is_declared() -> None:
    with pytest.raises(ValueError, match="a spend action declares a happy_path"):
        Action(
            name="rubric_propose",
            summary="Draft a rubric.",
            workflow="Curate",
            permission="spend",
            params=_DraftParams,
            result=JobsStarted,
            handler=_draft_in_job,
            example={},
            long_running=True,
        )


async def test_the_kit_passes_the_whole_catalogue_over_a_two_store_router() -> None:
    """Every case again, each host over a router keeping what runs read in one store and what happened in another.

    A job's record, its runs and its results land in the record store, its template and cases in the other, and an
    analysis wherever derived documents go: job_poll, a lease's renewal, a cancel's merge and a settle's conditional
    write each reach the record they name through the route.
    """
    route = DocTypeRoute(
        by="origin", to={"input": "given", "record": "happened", "derived": "given"}, unregistered="given"
    )

    def routed(guard: CompletionGuard) -> JobsConformanceHost:
        stores = {"given": InMemoryDocumentStore(), "happened": InMemoryDocumentStore()}
        RoutedDocumentStore.relocate(stores, route, scope_ids=[], routing_scope="evals-routing")
        built = conformance_host(guard, store=RoutedDocumentStore(stores, route, routing_scope="evals-routing"))
        held.append(stores)
        return built

    held: list[dict[str, InMemoryDocumentStore]] = []
    for case in jobs_conformance_cases(eval_catalogue((_host_action(_draft_in_job),)), job_timeout_s=30.0):
        await case.check(routed)
    job_records = {"eval_launch", "eval_sweep", "eval_second_judge_pass", "eval_judge_temperature_check"}
    written = {
        doc_type
        for stores in held
        for doc_type in job_records | {"eval_action_job"}
        if stores["happened"].by_doc_type(doc_type, CONFORMANCE_SCOPE)
    }
    assert written == job_records | {"eval_action_job"}, "every job record was written to, and read from, its store"
    assert not any(stores["given"].by_doc_type("eval_launch", CONFORMANCE_SCOPE) for stores in held)
