"""The claims re-check (``claim_recheck``): a stored grade's unverifiable claims asked on the web again, after the run.

Pinned here, through the action a host's agent drives, with a scripted judge and search port and nothing paid:

- only the claims a grade reads unverifiable are asked about; a claim case evidence decided never is;
- the reading is per arm: moved to supported, moved to contradicted, left unverifiable (inconclusive, skipped, lost);
- the runs' own grades, results and traces are as they were: the reading is the job's, beside them;
- it is priced before it spends: past its own cap, above the host's, or with no search port it is refused with nothing
  called or ledgered; each call and search it makes is ledgered under its purpose, a search as the port's query.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from threetears.evals.analysis.out_of_run_spend import out_of_run_spend_text, scope_out_of_run_spend
from threetears.evals.analysis.claim_read import GradedCell
from threetears.evals.actions import Caller, MountedTool, eval_catalogue, standard_tools
from threetears.evals.kernel.claims.grading import criterion_fingerprint, criterion_steps, grade_tally
from threetears.evals.ops.host import OpsHost
from threetears.evals.schema import WebBudget, WebPage, WebSearchResult
from threetears.evals.schema.completion import CompletionClient
from threetears.evals.schema.out_of_run_spend import OutOfRunSpend
from threetears.evals.schema.models import (
    ClaimCriterion,
    ClaimGrade,
    EvalTrace,
    PageBudget,
    RepairBudget,
    eval_trace_doc_id,
)
from packages.evals.tests.claim_read_support import graded_cell
from packages.evals.tests.fixtures.toyhost.run import toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, OpsFixture, ops_fixture, settled

JUDGE = "scripted/claims-judge"
SECOND = "scripted/second-judge"
PORT = "scripted-search"
CRITERION = ClaimCriterion(
    name="almanac.claims",
    pages=PageBudget(per_document_chars=2000, total_chars=4000, window_chars=1000),
    repairs=RepairBudget(rounds=1, max_items_per_cell=2),
    judge="builtin",
)
#: Each cell's claims: the first and the last unverifiable, the middle one decided by case evidence.
VERDICTS = ("unverifiable", "supported", "unverifiable")
WEB = WebBudget(max_queries_per_claim=1, max_checked_per_cell=2, results_per_query=1, page_chars=400, window_chars=200)

#: A claim as graded_cell writes it: its place in the cell, its shelf and its year.
_CLAIM = re.compile(r"Pamphlet (\d+) of shelf (.+?) was printed in (\d+)\.")


@dataclass(frozen=True)
class _Reply:
    """One completion, shaped as the engine's completion port describes it."""

    content: str
    stop_reason: str = "end_turn"
    model: str = JUDGE
    served_model: str | None = JUDGE
    input_tokens: int | None = 300
    output_tokens: int | None = 60
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    price_source: str | None = "scripted"
    temperature: float | None = None
    sent_settings: Any = None


def _claim_of(user: str) -> re.Match[str]:
    """The claim a web call asks about: the text under its claim heading."""
    asked = user.split("# The claim\n\n", 1)[1].split("\n\n#", 1)[0]
    found = _CLAIM.search(asked)
    assert found is not None, asked
    return found


# parity-with: threetears.evals.schema.completion.BoundCompletionClient
@dataclass
class _FakeWebJudge:
    """Searches each claim by its own words, and reads a page as the search port wrote it: the first claim of a cell
    stated true, the last stated false (the page names another year). Records each call's reply schema."""

    model_name: str = JUDGE
    usd_per_call: float | None = 0.001
    asked: list[str] = field(default_factory=list)
    closed: int = 0
    #: After this many calls, each call is priced a hundredfold: a price that rose after the re-check was admitted.
    rises_after: int | None = None

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        del system, user, response_format
        if self.usd_per_call is not None and self.rises_after is not None and len(self.asked) >= self.rises_after:
            return self.usd_per_call * 100
        return self.usd_per_call

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        del system
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        self.asked.append(name)
        claim = _claim_of(user)
        if name == "claim_web_queries":
            return _Reply(json.dumps({"queries": [claim.group(0)]}))
        at, year = int(claim.group(1)), claim.group(3)
        outcome = "true" if at == 0 else "false"
        stated = year if at == 0 else _OTHER_YEAR
        return _Reply(
            json.dumps({"outcome": outcome, "ids": ["W1.1"], "subject": f"Pamphlet {at}", "value": stated}),
            model=self.model_name,
            served_model=self.model_name,
        )

    async def aclose(self) -> None:
        self.closed += 1


_OTHER_YEAR = "1999"


# parity-with: threetears.evals.schema.web_search.WebSearch
@dataclass
class _FakeWebSearch:
    """Answers a search for a claim with one page: the claim itself for the first claim of a cell, the claim with
    another year for any other. Records every query."""

    usd_per_query: float | None = 0.01
    identity: str = PORT
    queries: list[str] = field(default_factory=list)
    #: The search, counted from 1, the port fails.
    fails_at: int | None = None
    #: The search, counted from 1, from which the port answers without searching, as a host's cache does.
    cached_from: int | None = None

    async def search(self, query: str) -> WebSearchResult:
        self.queries.append(query)
        if len(self.queries) == self.fails_at:
            raise ConnectionError("the search port is down")
        claim = _CLAIM.search(query)
        assert claim is not None, query
        text = query if claim.group(1) == "0" else query.replace(claim.group(3), _OTHER_YEAR)
        page = WebPage(url=f"https://example.org/{len(self.queries)}", title="", text=text)
        searched = self.cached_from is None or len(self.queries) < self.cached_from
        return WebSearchResult(pages=(page,), searched=searched)

    def price_ceiling(self) -> float | None:
        return self.usd_per_query


@dataclass
class _World:
    host: OpsHost
    fixture: OpsFixture
    judges: list[_FakeWebJudge]
    #: Each port the host's factory built, in order: a copy of the world's prototype, its queries its own.
    ports: list[_FakeWebSearch]

    @property
    def port(self) -> _FakeWebSearch:
        """The port the latest re-check searched on; an unused one when none was built."""
        return self.ports[-1] if self.ports else _FakeWebSearch()


#: A fingerprint no build of today computes: a grade stored under an older definition of the criterion.
_OLDER_FINGERPRINT = "f" * 64


def _skipped(grade: ClaimGrade) -> ClaimGrade:
    """``grade`` as its run's web step left it past the cell's budget: each unverifiable claim nominated by the judge
    and read ``skipped_cap``, never searched."""
    claims = [
        claim.model_copy(update={"suspect": True, "nominated_by": "judge", "web": "skipped_cap"})
        if claim.verdict == "unverifiable"
        else claim
        for claim in grade.claims
    ]
    return ClaimGrade.model_validate({**grade.model_dump(), "claims": [c.model_dump() for c in claims]})


def _conflicted(grade: ClaimGrade, place: int) -> ClaimGrade:
    """``grade`` with the claim at ``place`` one case evidence both supports and contradicts: it reads unverifiable."""
    claims = [
        claim.model_copy(update={"evidence_conflict": True}) if at == place else claim
        for at, claim in enumerate(grade.claims)
    ]
    return ClaimGrade.model_validate({**grade.model_dump(), "claims": [c.model_dump() for c in claims]})


def _world(
    *,
    port: _FakeWebSearch | None = None,
    web_search: bool = True,
    pre_spread: bool = False,
    verdicts: tuple[str, ...] = VERDICTS,
    restates: tuple[int | None, ...] | None = None,
    conflicted: int | None = None,
    rises_after: int | None = None,
) -> _World:
    """The toy corpus campaign graded under a claim criterion with no web budget: each run records the judge, and
    every cell holds three claims (:data:`VERDICTS`), its trace the grade and the evidence.

    ``pre_spread``: graded instead as a build before the web budget was spread across units stored it, under a
    criterion with a web budget: its unverifiable claims read ``skipped_cap``, its tally holds no per-unit web reach
    (``web_units``), and its fingerprint is one today's definition does not compute. ``verdicts`` and ``restates`` are
    each cell's claims instead; ``conflicted`` is a claim case evidence both supports and contradicts; and
    ``rises_after`` prices the judge's calls a hundredfold after that many."""
    fixture = off_loop(ops_fixture)
    storage = fixture.host.eval_host.storage
    criterion = CRITERION.model_copy(update={"web": WEB}) if pre_spread else CRITERION
    template = toyhost_template().model_copy(update={"claim_criteria": [criterion]})
    off_loop(storage.save_template, template)
    fingerprint = (
        _OLDER_FINGERPRINT
        if pre_spread
        else criterion_fingerprint(CRITERION, *criterion_steps(CRITERION, cast(CompletionClient, _FakeWebJudge())))
    )
    shelves = 0
    for run_id in fixture.campaign.run_ids:
        run = off_loop(storage.load_eval_run, run_id, TOYHOST_SCOPE)
        assert run is not None
        off_loop(
            storage.save_eval_run,
            run.model_copy(update={"template_id": template.id, "judge_model": JUDGE, "judge_temperature": 0.0}),
        )
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            shelves += 1
            cell = graded_cell(
                run_id,
                f"shelf {shelves}",
                list(verdicts),
                case_id=result.test_case_id,
                restates=restates,
                fingerprint=fingerprint,
            )
            if conflicted is not None:
                cell = GradedCell(
                    cell.run_id, cell.result_id, cell.case_id, _conflicted(cell.grade, conflicted), cell.evidence
                )
            if pre_spread:
                cell = GradedCell(cell.run_id, cell.result_id, cell.case_id, _skipped(cell.grade), cell.evidence)
            trace = EvalTrace(
                id=eval_trace_doc_id(result.id),
                scope_id=TOYHOST_SCOPE,
                result_id=result.id,
                eval_run_id=run_id,
                claim_evidence=cell.evidence,
                claim_grades={CRITERION.name: cell.grade},
            )
            tally = grade_tally(cell.grade, cell.evidence, criterion, derivation=None, cut=None)
            if pre_spread:
                tally = tally.model_copy(update={"web_units": ()})
            stored = result.model_copy(
                update={
                    "claim_tallies": {CRITERION.name: tally},
                    "claim_fingerprints": {CRITERION.name: fingerprint},
                    "has_trace": True,
                }
            )
            off_loop(storage.save_eval_result, stored, trace)
    judges: list[_FakeWebJudge] = []

    def clients(role: str, model: str | None, *, temperature: float | None = None) -> _FakeWebJudge:
        client = _FakeWebJudge(model_name=model or JUDGE, rises_after=rises_after)
        judges.append(client)
        return client

    prototype = port or _FakeWebSearch()
    ports: list[_FakeWebSearch] = []

    def build_port() -> _FakeWebSearch:
        built = replace(prototype, queries=[])
        ports.append(built)
        return built

    launch = fixture.host.launch
    changes: dict[str, Any] = {"clients": clients, "web_search": build_port if web_search else None}
    eval_host = replace(launch.eval_host, **changes)
    return _World(replace(fixture.host, launch=replace(launch, eval_host=eval_host)), fixture, judges, ports)


def _evals() -> MountedTool:
    return {tool.name: tool for tool in eval_catalogue().mount_all(standard_tools())}["evals"]


async def _call(host: OpsHost, action: str, caller: Caller = CALLER, **params: Any) -> Any:
    return await _evals().call({"action": action, **params}, host=host, caller=caller)


def _budget(web: WebBudget = WEB) -> dict[str, int]:
    """A web budget as the action takes it."""
    return {
        "recheck_queries_per_claim": web.max_queries_per_claim,
        "recheck_claims_per_cell": web.max_checked_per_cell,
        "recheck_results_per_query": web.results_per_query,
        "recheck_page_chars": web.page_chars,
        "recheck_window_chars": web.window_chars,
    }


async def _recheck(world: _World, **params: Any) -> Any:
    return await _call(
        world.host,
        "claim_recheck",
        claim_criterion=CRITERION.name,
        campaign_id=world.fixture.campaign.id,
        recheck_judge=params.pop("recheck_judge", JUDGE),
        max_recheck_cost_usd=params.pop("max_recheck_cost_usd", 4.0),
        **{**_budget(), **params},
    )


async def _reading(world: _World, **params: Any) -> dict[str, Any]:
    started = await _recheck(world, **params)
    assert not started.is_error, started.text
    job_id = started.structured["jobs"][0]["job_id"]
    status = await settled(world.host, job_id)
    assert status.state == "completed" and status.result is not None, status
    assert status.result["recheck_id"] == job_id, "the reading names its re-check by its job"
    return status.result


def _stored(world: _World) -> list[tuple[Any, Any]]:
    storage = world.host.eval_host.storage
    held = []
    for run_id in world.fixture.campaign.run_ids:
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            trace = off_loop(storage.load_eval_trace, result.id, TOYHOST_SCOPE)
            held.append((result.model_dump(mode="json"), trace.model_dump(mode="json") if trace else None))
    return sorted(held, key=lambda pair: str(pair[0]["id"]))


async def test_a_recheck_reads_each_arms_unverifiable_claims_on_the_web_beside_the_runs_grades() -> None:
    world = _world()
    before = _stored(world)

    reading = await _reading(world)

    cells = reading["cells"]
    assert cells and all(cell["supported"] == [0] and cell["contradicted"] == [2] for cell in cells)
    assert all(not (cell["inconclusive"] or cell["skipped"] or cell["lost"]) for cell in cells)
    assert not any("Pamphlet 1 " in query for query in world.port.queries), "a claim case evidence decided is not asked"
    assert len(world.port.queries) == 2 * len(cells), "one search for each unverifiable claim"
    arms = reading["arms"]
    assert {arm["variant_key"] for arm in arms} == {cell["variant_key"] for cell in cells}, "read per arm"
    for arm in arms:
        assert (arm["claims"], arm["supported"], arm["contradicted"], arm["unverifiable"]) == (
            2 * arm["cells"],
            arm["cells"],
            arm["cells"],
            0,
        )
    assert (reading["judge_model"], reading["web_search"]) == (JUDGE, PORT)
    assert _stored(world) == before, "the runs' results and traces are as they were"
    spends = off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE)
    searched = [spend for spend in spends if spend.provider_unit == "query"]
    assert len(searched) == len(world.port.queries) == reading["searches"]
    assert {(spend.model, spend.cost_usd) for spend in searched} == {(PORT, 0.01)}, "a search is the port's query"
    assert len(spends) - len(searched) == reading["calls"] == 4 * len(cells), "a query call and a verdict call a claim"
    assert {spend.purpose for spend in spends} == {"judge"}, "the run's own judge"
    assert all(spend.priced_ceiling_usd is not None for spend in spends), "each priced as it was sent"
    assert reading["cost_usd"] is not None and abs(reading["cost_usd"] - sum(s.cost_usd or 0 for s in spends)) < 1e-9
    assert all(judge.closed for judge in world.judges), "the judge's client is released"


async def test_a_recheck_reads_a_grade_stored_before_the_web_budget_was_spread_as_it_is() -> None:
    world = _world(pre_spread=True)
    before = _stored(world)
    assert all(
        "web_units" not in result["claim_tallies"][CRITERION.name]
        and result["claim_fingerprints"][CRITERION.name] == _OLDER_FINGERPRINT
        for result, _ in before
    ), "stored as a build before the spread wrote it"
    assert all(
        [claim["web"] for claim in trace["claim_grades"][CRITERION.name]["claims"]]
        == ["skipped_cap", "none", "skipped_cap"]
        for _, trace in before
    )

    reading = await _reading(world)

    assert reading["cells"] and all(
        cell["supported"] == [0] and cell["contradicted"] == [2] for cell in reading["cells"]
    ), "a claim its run's budget skipped is asked about"
    assert _stored(world) == before, "nothing stored is rewritten"


async def test_a_claim_case_evidence_disputes_or_one_restating_another_is_not_asked_about() -> None:
    # Claim 2 is in conflict (case evidence both ways); claim 3 restates claim 0. Both read unverifiable.
    world = _world(
        verdicts=("unverifiable", "supported", "unverifiable", "unverifiable"),
        restates=(None, None, None, 0),
        conflicted=2,
    )

    reading = await _reading(world)

    cells = reading["cells"]
    assert cells and all(
        (cell["supported"], cell["contradicted"], cell["skipped"]) == ([0], [], []) for cell in cells
    ), "only the claim neither disputed nor a restatement is asked about"
    assert not any(re.search(r"Pamphlet [23] ", query) for query in world.port.queries)
    assert all(arm["claims"] == arm["cells"] for arm in reading["arms"])


async def test_a_port_failing_a_search_loses_that_cells_claims_left_and_ledgers_the_search_as_raised() -> None:
    world = _world(port=_FakeWebSearch(fails_at=2))

    reading = await _reading(world)

    first, *rest = reading["cells"]
    # The first cell's second search fails: the claim checked first stands, the one it struck is lost.
    decided = first["supported"] + first["contradicted"]
    assert (len(decided), len(first["lost"]), first["loss"]) == (1, 1, "port_error"), first
    assert sorted(decided + first["lost"]) == [0, 2]
    assert rest and all(cell["supported"] == [0] and cell["contradicted"] == [2] for cell in rest), "its cell alone"
    spends = off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE)
    raised = [spend for spend in spends if spend.outcome == "raised"]
    assert [(spend.provider_unit, spend.failure) for spend in raised] == [("query", "ConnectionError")]
    assert reading["searches"] == len(world.port.queries)


async def test_a_call_priced_past_its_cells_worst_case_once_admitted_leaves_the_claims_left_skipped() -> None:
    # Two calls a claim: after the first claim's, the judge's price rises past what its cell was admitted at.
    world = _world(rises_after=2)

    reading = await _reading(world)

    first, *rest = reading["cells"]
    decided = first["supported"] + first["contradicted"]
    assert (len(decided), len(first["skipped"]), first["loss"]) == (1, 1, None), "a budget's stop, no loss"
    assert rest and all((cell["skipped"], cell["loss"]) == ([0, 2], None) for cell in rest), "the price stays risen"
    assert reading["calls"] == 2, "the first claim's query and verdict calls alone were sent"
    spends = off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE)
    assert len([spend for spend in spends if spend.provider_unit is None]) == reading["calls"], "nothing unsent"


async def test_a_recheck_bills_an_answer_its_port_served_without_searching_at_nothing_never_at_the_ceiling() -> None:
    world = _world(port=_FakeWebSearch(cached_from=2))

    await _reading(world)

    spends = off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE)
    searches = [spend for spend in spends if spend.provider_unit == "query"]
    assert len(searches) > 1, "the control: the recheck searched more than once"
    first, *served = sorted(searches, key=lambda spend: spend.created_at)
    assert (first.cost_usd, first.price_source) == (0.01, f"{PORT}:price_ceiling")
    assert {(spend.cost_usd, spend.price_source) for spend in served} == {(0.0, f"{PORT}:not_searched")}


async def test_the_out_of_run_spend_report_counts_a_rechecks_searches_apart_from_its_calls() -> None:
    world = _world()
    reading = await _reading(world)

    report = off_loop(scope_out_of_run_spend, world.host.eval_host, TOYHOST_SCOPE)

    assert (report.totals.n_calls, report.totals.n_searches) == (reading["calls"], reading["searches"])
    text = out_of_run_spend_text(report)
    assert f"{reading['calls']} call(s), {reading['searches']} search(es)" in text, text
    assert f"{PORT} query" in text


async def test_each_recheck_builds_its_own_search_port_once_and_makes_every_search_on_it() -> None:
    world = _world()

    first = await _reading(world)
    second = await _reading(world)

    assert len(world.ports) == 2, "the host's factory is called once a job"
    assert world.ports[0] is not world.ports[1], "two jobs, two ports"
    assert [len(port.queries) for port in world.ports] == [first["searches"], second["searches"]], (
        "every search of a job is made on its own port"
    )


async def test_a_budget_reaching_fewer_claims_than_a_cell_holds_leaves_the_rest_unverifiable_and_skipped() -> None:
    world = _world()

    reading = await _reading(world, recheck_judge=SECOND, recheck_claims_per_cell=1)

    cells = reading["cells"]
    assert all(len(cell["supported"] + cell["contradicted"]) == 1 and len(cell["skipped"]) == 1 for cell in cells)
    for arm in reading["arms"]:
        assert (arm["unverifiable"], arm["skipped"]) == (arm["cells"], arm["cells"])
    spends = off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE)
    assert {spend.purpose for spend in spends} == {"second_judge"}, "another judge than the run's is a second judge"


async def test_a_recheck_its_cap_cannot_pay_for_or_above_the_hosts_cap_is_refused_with_nothing_spent() -> None:
    world = _world()

    past = await _recheck(world, max_recheck_cost_usd=0.01)
    above = await _recheck(world, max_recheck_cost_usd=1000.0)

    assert past.is_error and "max_recheck_cost_usd" in past.text and "Nothing was called" in past.text, past.text
    assert above.is_error and "out-of-run cap" in above.text, above.text
    assert world.port.queries == [] and all(not judge.asked for judge in world.judges), "nothing is called"
    assert all(judge.closed for judge in world.judges), "every client built is released"
    assert off_loop(world.host.eval_host.storage.query_out_of_run_spend, TOYHOST_SCOPE) == []


async def test_a_recheck_on_a_host_with_no_search_port_or_an_unpriced_one_is_refused() -> None:
    portless = await _recheck(_world(web_search=False))
    unpriced = _world(port=_FakeWebSearch(usd_per_query=None))
    refused = await _recheck(unpriced)

    assert portless.is_error and "web_search" in portless.text, portless.text
    assert refused.is_error and "cannot be priced" in refused.text, refused.text
    assert unpriced.port.queries == []


def test_a_ledger_row_of_a_search_carries_no_tokens() -> None:
    row: dict[str, Any] = {
        "scope_id": TOYHOST_SCOPE,
        "purpose": "judge",
        "model": PORT,
        "outcome": "completed",
        "cost_usd": 0.01,
    }

    assert OutOfRunSpend(**row, provider_unit="query").model_dump()["provider_unit"] == "query"
    assert "provider_unit" not in OutOfRunSpend(**row).model_dump(), "a model call's row is as it was"
    with pytest.raises(ValidationError, match="carries no tokens"):
        OutOfRunSpend(**row, provider_unit="query", prompt_tokens=10)
