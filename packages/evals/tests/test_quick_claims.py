"""``Claims`` on the quick path: an eval graded by the claims in its answers, through the engine's own claims grader.

Every run here goes through ``Eval(...).run`` over a scripted grader that answers each call by the reply schema it is
sent and reads its answer off the prompt, as a model would: it lists each segment as one claim, and finds a claim
supported where a shown passage holds the same sentence, contradicted where a shown sentence on the same subject says
otherwise, and doubts a claim nothing shown covers. So every verdict below is a function of what the quick path
rendered and the engine forwarded, and nothing is spent.

An eval graded by ``Claims`` alone is judged: its template declares the criterion, its kind seats the judge, and
each answer's claims are graded on the grader's model. The case's own documents decide truth, read off a case field or
a callable; what the candidate read rides beside its answer on ``Answer.documents`` and grounds its claims, never
decides their truth, and is never cut for room the case's documents need. An answer is one unit unless a cut says
otherwise. A doubted claim is checked on the web through the search port given, and a page reads every claim reading
and its caveats as the engine ranks them. Readings of your own (``readers``, each a ``ClaimReading``) read each cell's frozen claims and
the run's own record (a case field, a callable, or ``Answer.session``, which no judge sees), are declared on the host
the eval builds and rank beside the criterion's own, and ``Result.claim_cells()`` reads every cell's readings and
verdicts back. The text is invented: a town's bridges and
towers.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.simulation_support import SeededDraws
from threetears.evals import Answer, Eval, Judge, grader
from threetears.evals.quick import ClaimReading, Claims, Document, as_host
from threetears.evals.analysis import campaign_report
from threetears.evals.analysis.bundle.schema import FamilyComparison
from threetears.evals.analysis.checks import Looks
from threetears.evals.analysis.depth import case_spread
from threetears.evals.analysis.report.aspect.contrasts import claim_share_plans
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown, report_markdown
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.separation import POWER, reading_cases_to_settle
from threetears.evals.analysis.stats import bet_decided_at
from threetears.evals.kernel import ValidationFailedError
from threetears.evals.kernel.host import ClaimView
from threetears.evals.kernel.claims.readings import claim_readings
from threetears.evals.quick import contract, one_call
from threetears.evals.quick.one_call import JUDGED_CALLABLE_KIND
from threetears.evals.run import get_result_trace, list_results, list_runs
from threetears.evals.run.authoring import get_template
from threetears.evals.run.remeasure import remeasure_run
from threetears.evals.schema import CompletionClient, EvalTrace, Segment, WebBudget, WebPage, WebSearchResult
from threetears.evals.schema.models import CLAIM_DOCUMENT_BYTES
from threetears.evals.storage import InMemoryDocumentStore

MODEL = "scripted/claims"
MEMORY = ":memory:"

#: A sentence the grader lists as one claim, and the passages it checks one against.
_SEGMENT = re.compile(r"Segment (\d+):\n(.*?)(?=\n\nSegment \d+:|\n\n# |\Z)", re.S)
#: A shown passage's or window's sentence, under its id (a title's ``.0`` line left out).
_LINE = re.compile(r"^\[([SW]\d+)\.([1-9]\d*)\] (.*)$", re.M)
_CLAIM = re.compile(r"^Claim (\d+), [^:]*: (.*)$", re.M)
_WEB_CLAIM = re.compile(r"^The claim: (.*)$", re.M)


@dataclass(frozen=True)
class _Reply:
    """One completion, in the attribute names the engine reads."""

    content: str
    stop_reason: str = "end_turn"
    model: str = MODEL
    served_model: str | None = MODEL
    input_tokens: int | None = 100
    output_tokens: int | None = 20
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    price_source: str | None = "scripted"
    temperature: float | None = None


def _shown(user: str) -> list[list[tuple[str, str]]]:
    """Each shown passage or window, in order, as its sentences under their ids."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for ref, index, sentence in _LINE.findall(user):
        groups.setdefault(ref, []).append((f"{ref}.{index}", sentence))
    return list(groups.values())


def _cited(claim: str, passages: list[list[tuple[str, str]]], *, contradicts: bool) -> dict[str, Any] | None:
    """The first shown sentence on the claim's subject (its first three words): a support where it says the same, a
    contradiction (when asked for) where it says otherwise, citing its id, its subject and its last word as the
    value."""
    subject = " ".join(claim.split()[:3])
    for sentences in passages:
        for at, sentence in sentences:
            same = sentence.rstrip(".") == claim.rstrip(".")
            if sentence.startswith(subject) and (same or contradicts):
                words = sentence.rstrip(".").split()
                stance = "supports" if same else "contradicts"
                return {"ids": [at], "stance": stance, "subject": subject, "value": words[-1]}
    return None


def _every_cited(claim: str, passages: list[list[tuple[str, str]]]) -> list[dict[str, Any]]:
    """Every shown passage's first sentence on the claim's subject, each as :func:`_cited` cites one: what a call told
    that one document overrides another cites, both sides at once."""
    cited = [_cited(claim, [passage], contradicts=True) for passage in passages]
    return [citation for citation in cited if citation is not None]


#: What a truth call's prompt says when a shown document overrides another, asking it to cite both sides.
_OVERRIDES_SHOWN = "overrides the others in it"


# parity-with: threetears.evals.schema.CompletionClient
@dataclass
class _FakeClaimsGrader:
    """Answers each claims call from what its prompt shows, and a rubric dimension a pass; records each schema asked."""

    model_name: str = MODEL
    asked: list[str] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        name = (response_format or {}).get("json_schema", {}).get("name", "")
        self.asked.append(name)
        self.prompts.append(f"{system}\n{user}")
        if name == "judge_reply":
            (key,) = re.findall(r'single key "([^"]+)"', system)
            return _Reply(json.dumps({"reasoning": "reads well", "criteria_scores": {key: "pass"}}))
        if name == "claim_listing":
            listed = [
                {
                    "segment": int(index),
                    "claim": text.strip(),
                    "excerpt": text.strip().rstrip("."),
                    "specific": True,
                    "hedged": False,
                    "attributed": False,
                    "scope": "world",
                    "restates": None,
                }
                for index, text in _SEGMENT.findall(user)
            ]
            return _Reply(json.dumps({"claims": listed}))
        passages = _shown(user)
        if name == "claim_truth":
            truth = []
            for index, claim in _CLAIM.findall(user):
                if _OVERRIDES_SHOWN in user:
                    every = _every_cited(claim, passages)
                    truth.append({"claim": int(index), "citations": every, "suspect": not every})
                    continue
                cited = _cited(claim, passages, contradicts=True)
                truth.append({"claim": int(index), "citations": [cited] if cited else [], "suspect": cited is None})
            return _Reply(json.dumps({"claims": truth}))
        if name == "claim_ground":
            ground = []
            for index, claim in _CLAIM.findall(user):
                cited = _cited(claim, passages, contradicts=False)
                if cited is not None:
                    del cited["stance"]
                ground.append({"claim": int(index), "citations": [cited] if cited else []})
            return _Reply(json.dumps({"claims": ground}))
        if name == "claim_web_queries":
            (claim,) = _WEB_CLAIM.findall(user)
            return _Reply(json.dumps({"queries": [claim]}))
        if name == "claim_web_verdict":
            (claim,) = _WEB_CLAIM.findall(user)
            cited = _cited(claim, passages, contradicts=True)
            if cited is None:
                return _Reply(json.dumps({"outcome": "inconclusive", "ids": None, "subject": None, "value": None}))
            outcome = "true" if cited.pop("stance") == "supports" else "false"
            return _Reply(json.dumps({"outcome": outcome, **cited}))
        raise AssertionError(f"the scripted grader was asked {name!r}, which no test here scripts")

    async def aclose(self) -> None:
        """Nothing to release."""


# parity-with: threetears.evals.schema.WebSearch
@dataclass
class _FakeSearch:
    """Answers every query with its one page, and records each query."""

    page: WebPage
    identity: str = "scripted-search"
    queries: list[str] = field(default_factory=list)

    async def search(self, query: str) -> WebSearchResult:
        self.queries.append(query)
        return WebSearchResult(pages=(self.page,), usd=0.0)

    def price_ceiling(self) -> float | None:
        return 0.0


#: A search port no test here searches: what a grader built only to be refused is handed.
_SEARCH = _FakeSearch(WebPage(url="https://example.org/none", title="None", text="Nothing here."))

#: Each case's source, which decides truth for every arm: a bridge's year, a tower's height.
CASES = [
    {"id": "bridge", "town": "Wexley", "source": "The Wexley bridge opened in 1932. It crosses the river once."},
    {"id": "tower", "town": "Harlow", "source": "The Harlow tower stands 90 metres tall. It is built of brick."},
]
TRUE = {"Wexley": "The Wexley bridge opened in 1932.", "Harlow": "The Harlow tower stands 90 metres tall."}
FALSE = {"Wexley": "The Wexley bridge opened in 1951.", "Harlow": "The Harlow tower stands 90 metres tall."}


async def careful(case: dict[str, Any]) -> str:
    """Say one fact about the town's landmark."""
    return TRUE[case["town"]]


async def careless(case: dict[str, Any]) -> str:
    """Say one fact about the town's landmark."""
    return FALSE[case["town"]]


def _results(result: Any, arm: str | None = None) -> list[Any]:
    """The arm's stored results (the one arm's, with none named), in case order."""
    summary = result.summary if arm is None else result.arms[arm]
    stored = off_loop(list_results, result.host.storage, summary.run_id, result.scope_id)
    # A case's stored id ends in its place in the case list.
    return sorted(stored, key=lambda cell: int(cell.test_case_id.rsplit("-", 1)[1]))


async def test_an_eval_graded_by_claims_alone_is_judged_on_the_claims_model() -> None:
    """With no Judge and no function grader, each answer's claims are graded all the same, on the grader's model."""
    client = _FakeClaimsGrader()
    result = await Eval(CASES, careless, [Claims(cast(CompletionClient, client), case_documents="source")], k=1).run(
        store=MEMORY
    )
    summary = result.summary

    assert (summary.status, summary.n_scored, summary.n_excluded) == ("completed", 2, 0)
    assert client.asked == ["claim_listing", "claim_truth"] * 2, "no rubric call, one listing and one truth call a cell"
    template = off_loop(get_template, result.host, summary.template_id or "", result.scope_id)
    assert template.candidate_kind == JUDGED_CALLABLE_KIND and template.rubric == []
    (criterion,) = template.claim_criteria
    assert (criterion.name, criterion.grounded_in, criterion.web) == ("answer.claims", None, None)
    assert template.claim_unit_names == {"answer.claims": "answer"}
    (run,) = off_loop(list_runs, result.host, result.scope_id)
    assert run.judge_model == MODEL, "the claims grader's model is the run's judge pin"

    bridge, tower = _results(result)
    assert claim_readings("answer.claims", bridge.claim_tallies["answer.claims"])["answer.claims_false_per_unit"] == 1
    assert claim_readings("answer.claims", tower.claim_tallies["answer.claims"])["answer.claims_false_per_unit"] == 0
    evidence = cast(EvalTrace, off_loop(get_result_trace, result.host.storage, bridge)).claim_evidence
    assert evidence is not None
    assert evidence.segments == (Segment(text="The Wexley bridge opened in 1951.", unit=0),), "one answer, one unit"
    ((source),) = evidence.documents or ()
    assert (source.provenance, source.text, source.title) == ("case", CASES[0]["source"], "case document 1")


async def test_a_comparison_ranks_its_arms_on_false_claims_and_the_page_reads_them() -> None:
    cases = [
        {"town": f"Town{index}", "source": f"The Town{index} bridge opened in {1900 + index}. It is old."}
        for index in range(12)
    ]

    async def recalls(case: dict[str, Any]) -> str:
        return cast(str, case["source"].split(" It ")[0])

    async def guesses(case: dict[str, Any]) -> str:
        index = int(case["town"].removeprefix("Town"))
        return f"The {case['town']} bridge opened in {1900 + index + index % 2 * 7}."

    result = await Eval(
        cases,
        {"recalls": recalls, "guesses": guesses},
        [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")],
        k=1,
        name="bridges",
    ).run(store=MEMORY)

    printed = result.render()
    assert (
        "False claims per answer (answer.claims, judged): guesses shown worse than recalls (lower is better)" in printed
    )
    page = report_markdown(result.report)
    assert "| False claims per answer (answer.claims, judged) | 0 | 0.50 (0.17 to 0.96) | +0.50 |" in page
    assert (
        "| Share of answers with a false claim (answer.claims, judged) | 0% (0 to 29) | 50% (17 to 83) | +50 pts |"
        in page
    )
    assert "Readings not shown" not in page, "every claim reading is carried by both arms"


async def _bridges(count: int) -> Any:
    """``count`` cases on two arms, one of which states every other bridge's year wrong."""
    cases = [
        {"town": f"Town{index}", "source": f"The Town{index} bridge opened in {1900 + index}. It is old."}
        for index in range(count)
    ]

    async def recalls(case: dict[str, Any]) -> str:
        return cast(str, case["source"].split(" It ")[0])

    async def guesses(case: dict[str, Any]) -> str:
        index = int(case["town"].removeprefix("Town"))
        return f"The {case['town']} bridge opened in {1900 + index + (index + 1) % 2 * 7}."

    grading = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", grounded_in="case")
    return await Eval(cases, {"recalls": recalls, "guesses": guesses}, [grading], k=1, name="bridges").run(store=MEMORY)


def _claim_shares(result: Any) -> list[FamilyComparison]:
    (family,) = result.report.bundle.multiple_comparisons.families
    return [one for one in family.comparisons if one.name.endswith(("false_unit_share", "grounded_share"))]


async def test_an_undecided_claim_share_says_about_how_many_cases_would_decide_it() -> None:
    """Eight cases, half of them wrong on one arm, leave both share readings undecided: the page and the print say about
    how many cases would decide them and how often a run of that many does, as an estimate to plan by, and one of that
    many whose cases come out like these does (#1304)."""
    few = await _bridges(8)
    said = (
        "Planning estimate for guesses against recalls: if new cases come out like these, about 23 cases in all would "
        "decide Share of answers with a false claim (answer.claims, judged) and Grounded share of specific claims "
        "(answer.claims, judged) four times in five."
    )
    assert [one.verdict for one in _claim_shares(few)] == ["not_separated", "not_separated"]
    assert said in few.render().splitlines()
    assert said in report_markdown(few.report)
    assert said in campaign_report_markdown(few.page)

    enough = await _bridges(23)
    assert [one.verdict for one in _claim_shares(enough)] == ["regressed", "regressed"]
    assert "Planning estimate" not in enough.render(), "a decided reading, and one every arm reads alike, plan nothing"


async def test_a_campaign_s_estimate_says_which_look_it_is_for() -> None:
    """The same undecided shares, read as a campaign reads them, once a look: the estimate is for the campaign's next look
    at every row it is decided on, or, where its looks are spent, for a new campaign's one. It was sized at the level
    today's interval was read at, whichever look came next. A lead, which decides nothing, gets none."""
    bundle = (await _bridges(8)).report.bundle
    (family,) = bundle.multiple_comparisons.families

    def said(looks: Looks, rows: int) -> list[str]:
        read = [one.model_copy(update={"evidence_better": None, "evidence_worse": None}) for one in family.comparisons]
        campaign = family.model_copy(update={"comparisons": read, "family_size": rows})
        families = bundle.multiple_comparisons.model_copy(update={"families": [campaign]})
        scope = bundle.reading_scope.model_copy(update={"looks": looks})
        return claim_share_plans(bundle.model_copy(update={"multiple_comparisons": families, "reading_scope": scope}))

    (one,) = [
        comparison for comparison in _claim_shares(await _bridges(8)) if comparison.name.endswith("grounded_share")
    ]
    assert one.case_values is not None and one.delta is not None
    spread, change = case_spread(one.case_values, None), 100 * one.delta

    def size(level: float) -> int:
        return reading_cases_to_settle(spread, change, 0.0, level, sided=2, power=POWER)

    (going,) = said(Looks(planned=3, taken=1), 4)
    assert going.startswith("Planning estimate for ") and ", at this campaign's next look: if new cases" in going
    assert f"about {size(1 - 0.05 / 3 / 4)} cases in all would decide" in going
    (spent,) = said(Looks(planned=1, taken=1), 4)
    assert ", in a new campaign with one look planned, as this one's are spent: if new cases" in spent
    assert f"about {size(1 - 0.05 / 4)} cases of its own would decide" in spent
    assert said(Looks(planned=3, taken=1), 0) == []


@pytest.mark.parametrize(("cases", "seed"), [(8, 20270101), (12, 20270102)])
async def test_a_planning_estimate_is_the_run_its_own_test_has_decided_in_about_four_times_in_five(
    cases: int, seed: int
) -> None:
    """Seeded simulation of what the sentence says. A quick reading's test is a bet read after every case, so a run
    decides as soon as it does, at the level its family of readings is read at: each simulated run is today's cases
    carried on to the printed count with new ones drawn from them. The estimate once stopped where today's cases,
    repeated in order, decide, a count such a run decides by about half the time."""
    ran = await _bridges(cases)
    (family,) = ran.report.bundle.multiple_comparisons.families
    share = _claim_shares(ran)[0]
    assert share.evidence_better is not None and share.case_values is not None, "the control: the bet reads it"
    assert family.interval_level is not None and family.interval_level > 0.95, "the control: several readings"
    (counted,) = re.findall(r"about (\d+) cases in all would decide .+ four times in five\.", ran.render())
    pairs = list(zip(*share.case_values, strict=True))
    draws, runs, decided = SeededDraws(seed), 1000, 0
    for _ in range(runs):
        carried = [*pairs, *(pairs[int(draws.random() * cases)] for _ in range(int(counted) - cases))]
        control, contrast = [a for a, _ in carried], [b for _, b in carried]
        found = bet_decided_at(control, contrast, value_range=(0.0, 1.0), alpha=1 - family.interval_level)
        decided += found is not None
    assert 0.76 <= decided / runs <= 0.92, (counted, decided / runs)


def _says_something(case: Mapping[str, Any], out: str) -> bool:
    return bool(out)


def _compared(cases: list[dict[str, Any]], model: str) -> Eval:
    """Two arms graded by a function, a judge and claims, the last two on ``model``."""
    client = cast(CompletionClient, _FakeClaimsGrader(model_name=model))
    graders = [_says_something, Judge(client, {"plain": "It is plain."}), Claims(client, case_documents="source")]
    return Eval(cases, {"v1": careful, "v2": careless}, graders, k=1, name="towns", cell_timeout_s=60)


async def test_a_comparison_that_cannot_continue_is_graded_by_its_claims_when_it_runs_afresh() -> None:
    """Another judge model reads otherwise than the runs before it, which is found once the new runs have run: every
    case then runs again as a new comparison, graded by every grader the eval lists."""
    store = InMemoryDocumentStore()
    await _compared(CASES[:1], MODEL).run(store=store)

    again = await _compared(CASES, "scripted/other-grader").run(store=store)

    assert any(said.startswith("A new comparison: ") for said in again.disclosures), again.disclosures
    for arm, false in (("v1", 0), ("v2", 1)):
        cells = _results(again, arm)
        assert [cell.host_measures["_says_something"] for cell in cells] == [1.0, 1.0]
        assert all(cell.claim_fingerprints for cell in cells), "each cell's claims were graded"
        read = off_loop(again.claim_cells, arm)
        assert sum(cell.readings["answer.claims_false_per_unit"] for cell in read) == false


async def test_a_comparison_run_afresh_is_launched_with_every_argument_it_was_first_launched_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first launch and the one that takes its place when it cannot continue differ only in what they continue and
    what they say of it, whatever a launch comes to take."""
    launches: list[dict[str, Any]] = []
    launch = one_call.launch_arms

    async def recorded(*args: Any, **kwargs: Any) -> one_call.Launched:
        launches.append(dict(inspect.signature(launch).bind(*args, **kwargs).arguments))
        return await launch(*args, **kwargs)

    monkeypatch.setattr(one_call, "launch_arms", recorded)
    monkeypatch.setattr(contract, "launch_arms", recorded)
    store = InMemoryDocumentStore()
    await _compared(CASES[:1], MODEL).run(store=store)
    await _compared(CASES, "scripted/other-grader").run(store=store)

    _, first, afresh = launches
    assert first.pop("earlier") is not None and afresh.pop("earlier", None) is None
    assert first.pop("said") is None and afresh.pop("said").startswith("A new comparison: ")
    # Named, not only equal: one left at its default reads equal until an eval sets it.
    assert set(afresh) == set(inspect.signature(launch).parameters) - {"earlier", "said"}
    assert {name: afresh[name] for name in first} == first
    assert all(afresh[name] is None for name in set(afresh) - set(first)), "only what the first left at its default"


async def test_what_the_candidate_read_grounds_its_claims_and_reading_nothing_reads_zero() -> None:
    """``Answer.documents`` is the candidate's own: it grounds a claim, and an arm that read none reads a share of 0."""
    notes = {town: f"{text} Noted from the town archive." for town, text in TRUE.items()}

    async def researched(case: dict[str, Any]) -> Answer:
        return Answer(TRUE[case["town"]], documents=[Document(notes[case["town"]], title="archive notes")])

    async def recalled(case: dict[str, Any]) -> Answer:
        return Answer(TRUE[case["town"]], documents=())

    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run")
    result = await Eval(CASES, {"researched": researched, "recalled": recalled}, [claims], k=1, name="grounding").run(
        store=MEMORY
    )

    for arm, share in (("researched", 1.0), ("recalled", 0.0)):
        for cell in _results(result, arm):
            assert (
                claim_readings("answer.claims", cell.claim_tallies["answer.claims"])["answer.claims_grounded_share"]
                == share
            )
    first = _results(result, "researched")[0]
    evidence = cast(EvalTrace, off_loop(get_result_trace, result.host.storage, first)).claim_evidence
    assert evidence is not None
    ((read),) = evidence.documents or ()
    assert (read.provenance, read.title) == ("run", "archive notes")
    stored = cast(EvalTrace, off_loop(get_result_trace, result.host.storage, first))
    assert "archive" not in json.dumps(stored.trace), "the answer is stored as it was given, its documents apart"
    # Nothing decided truth, which each cell's tally records: no false-claims figure, on this result's pages or on one
    # read again from the store (#1303).
    unchecked = "Nothing on record checked whether the claims on answer.claims are true in "
    assert unchecked in result.render()
    again = off_loop(campaign_report, result.host, result.campaign_id, result.scope_id)
    for page in (report_markdown(result.report), *map(campaign_report_markdown, (result.page, again))):
        assert unchecked in page
        assert "never as 0" in page
    for cell in (*_results(result, "researched"), *_results(result, "recalled")):
        tally = cell.claim_tallies["answer.claims"]
        assert tally.truth_sourced is False
        assert not any("false" in name for name in claim_readings("answer.claims", tally))


async def test_an_answer_that_says_nothing_of_what_it_read_fails_a_run_grounded_in_it() -> None:
    result = await Eval(
        CASES, careful, [Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run")], k=1
    ).run(store=MEMORY)

    assert result.summary.status == "failed"
    assert "return Answer(value, documents=[...]), with documents=() where it read none" in result.render()


async def test_a_quick_host_declares_its_claims_cut_current_and_a_renamed_cut_refuses_a_re_measure(
    tmp_path: Path,
) -> None:
    """A Claims grader's cut is the host's current one (#1439): renamed, a re-measure of a run counted under the old
    name is refused naming both, since nothing re-cuts a quick eval's answers."""
    store = tmp_path / "evals.sqlite"
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")
    first = await Eval(CASES, careless, [claims], k=1).run(store=store)
    assert first.host.profile.claim_cuts == frozenset({claims.segmentation})
    (run,) = off_loop(list_runs, first.host, first.scope_id)

    renamed = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", segmentation="answers-v2")
    host = as_host([Eval(CASES, careless, [renamed], k=1)], store=store)

    assert host.profile.claim_cuts == frozenset({"answers-v2"})
    with pytest.raises(ValidationFailedError, match=rf"cut '{re.escape(claims.segmentation)}'.*'answers-v2'"):
        await remeasure_run(host, run.id, first.scope_id, apply=True)


async def test_a_cut_makes_each_entry_a_unit_and_names_it() -> None:
    """A structured answer cut into entries: each entry a unit, a page calling it an entry; Segment values carry a
    piece in no unit and the host's own tags."""

    async def scout(case: dict[str, Any]) -> dict[str, Any]:
        return {"summary": "Two landmarks.", "entries": [TRUE["Wexley"], FALSE["Harlow"]]}

    def entries(case: Mapping[str, Any], answer: dict[str, Any]) -> list[str]:
        return list(answer["entries"])

    def tagged(case: Mapping[str, Any], answer: dict[str, Any]) -> list[Segment]:
        return [
            Segment(text=answer["summary"]),
            *(Segment(text=text, unit=at, tags={"entry": str(at)}) for at, text in enumerate(answer["entries"])),
        ]

    source = " ".join(TRUE.values())
    cases = [{"id": "landmarks", "source": source}]
    by_text = await Eval(
        cases,
        scout,
        [Claims(cast(CompletionClient, _FakeClaimsGrader()), unit="entry", segments=entries, case_documents="source")],
        k=1,
    ).run(store=MEMORY)
    (cell,) = _results(by_text)
    tally = cell.claim_tallies["answer.claims"]
    assert (tally.units, tally.units_with_false) == (2, 0), "the second entry agrees with its source"
    template = off_loop(get_template, by_text.host, by_text.summary.template_id or "", by_text.scope_id)
    assert template.claim_unit_names == {"answer.claims": "entry"}
    evidence = cast(EvalTrace, off_loop(get_result_trace, by_text.host.storage, cell)).claim_evidence
    assert evidence is not None and evidence.segmentation.endswith("entries")
    assert [segment.unit for segment in evidence.segments] == [0, 1]

    by_segment = await Eval(
        cases,
        scout,
        [
            Claims(
                cast(CompletionClient, _FakeClaimsGrader()),
                segments=tagged,
                segmentation="scout-v1",
                case_documents="source",
            )
        ],
        k=1,
    ).run(store=MEMORY)
    (cell,) = _results(by_segment)
    evidence = cast(EvalTrace, off_loop(get_result_trace, by_segment.host.storage, cell)).claim_evidence
    assert evidence is not None and evidence.segmentation == "scout-v1"
    assert [(segment.unit, segment.tags) for segment in evidence.segments] == [
        (None, {}),
        (0, {"entry": "0"}),
        (1, {"entry": "1"}),
    ]
    assert cell.claim_tallies["answer.claims"].units == 2, "the summary's claims count, outside every unit"


async def test_a_doubted_claim_is_checked_on_the_search_given_and_a_skipped_one_is_said() -> None:
    """No case evidence covers the claims, so the grader doubts them, and the web decides what its budget reaches: an
    answer of two sentences, one unit, so its budget goes in claim order (across units it is spread, which
    ``test_claims_web`` proves)."""
    page = WebPage(url="https://example.org/wexley", title="Wexley", text="The Wexley bridge opened in 1932.")
    search = _FakeSearch(page)

    async def two_claims(case: dict[str, Any]) -> list[str]:
        return [FALSE["Wexley"], "The Wexley market opens on Sundays."]

    def each(case: Mapping[str, Any], answer: list[str]) -> list[Segment]:
        return [Segment(text=text, unit=0) for text in answer]

    budget = WebBudget(
        max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=400, window_chars=200
    )
    cases = [{"id": f"wexley-{at}", "town": "Wexley", "at": at} for at in range(2)]
    result = await Eval(
        cases,
        two_claims,
        [Claims(cast(CompletionClient, _FakeClaimsGrader()), segments=each, search=search, web=budget)],
        k=1,
    ).run(store=MEMORY)

    assert search.queries == [FALSE["Wexley"]] * 2, "one search a cell, for the first doubted claim"
    for cell in _results(result):
        grade = cast(EvalTrace, off_loop(get_result_trace, result.host.storage, cell)).claim_grades["answer.claims"]
        first, second = grade.claims
        assert (first.verdict, first.graded_against, first.web) == ("contradicted", "web", "checked")
        assert (second.verdict, second.web) == ("unverifiable", "skipped_cap")
    page_text = report_markdown(result.report)
    assert "| False claims per answer (answer.claims, judged) | 1.0 ± 0 | 2 |" in page_text
    caveats = {
        caveat.id: caveat.cls
        for caveat in cast("list[Any]", report_input(campaign_bundle(result.report.bundle)).caveat_list)
    }
    assert caveats["claims_web_skipped:answer.claims"] == "B", "a claim the web budget skipped is said"
    assert (
        "The web check of answer.claims left claims unchecked in 2 cells of two_claims: each reads unverifiable, never "
        "false, so its false claims there may be undercounted."
    ) in page_text, "and the page says so under its scoreboard"
    assert caveats["judge_uncalibrated"] == "C", "a claims grader checked against nothing yet is said"


async def test_a_judge_and_claims_grade_one_eval_on_one_model() -> None:
    client = _FakeClaimsGrader()
    judge = Judge(cast(CompletionClient, client), {"clear": "The answer is clear."})
    result = await Eval(
        CASES, careful, [judge, Claims(cast(CompletionClient, client), case_documents="source")], k=1
    ).run(store=MEMORY)

    assert result.summary.status == "completed"
    assert sorted(set(client.asked)) == ["claim_listing", "claim_truth", "judge_reply"]
    for cell in _results(result):
        assert [score.dim for score in cell.rubric_scores] == ["answer.clear"]
        assert claim_readings("answer.claims", cell.claim_tallies["answer.claims"])["answer.claims_false_per_unit"] == 0


async def test_a_case_missing_its_evidence_field_is_left_out_by_name() -> None:
    cases = [CASES[0], {"id": "unsourced", "town": "Harlow"}]
    result = await Eval(
        cases, careful, [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")], k=1
    ).run(store=MEMORY)

    assert (result.summary.n_scored, result.summary.n_excluded) == (1, 1)
    assert "reads the case's evidence from 'source', which this case lacks" in result.render()


def test_the_case_s_documents_are_never_cut_for_what_an_arm_read() -> None:
    """Each provenance has its own half of a cell's room: an arm that read a great deal cuts only its own pages, so
    truth reads the same case documents whatever an arm read."""
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", grounded_in="run")
    source = "The Wexley bridge opened in 1932. " * 2000
    read = [Document("A page about the bridge. " * 20000, title=f"page {at}") for at in range(3)]

    evidence = claims.evidence({"source": source}, "The Wexley bridge opened in 1932.", read)

    case, *pages = evidence.documents or ()
    assert (case.provenance, case.text) == ("case", source)
    assert [page.provenance for page in pages] == ["run"] * 3
    assert all("(cut to its first" in page.title and len(page.text) < len(read[0].text) for page in pages)
    held = sum(len(json.dumps(document.model_dump(mode="json")).encode()) for document in evidence.documents or ())
    assert held <= CLAIM_DOCUMENT_BYTES


def test_a_case_s_documents_read_from_a_field_or_a_callable() -> None:
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="sources")
    listed = {"sources": ["First text.", {"text": "Second text.", "title": "rules", "url": "https://example.org/r"}]}
    first, second = claims.evidence(listed, "An answer.", None).documents or ()
    assert (first.title, second.title, second.url) == ("case document 1", "rules", "https://example.org/r")

    rendered = Claims(
        cast(CompletionClient, _FakeClaimsGrader()), case_documents=lambda case: [Document(case["text"], title="given")]
    )
    (only,) = rendered.evidence({"text": "Its text."}, "An answer.", None).documents or ()
    assert (only.provenance, only.title, only.text) == ("case", "given", "Its text.")
    assert rendered.evidence({"text": "Its text."}, "An answer.", None).segments == (
        Segment(text="An answer.", unit=0),
    )
    assert (
        Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run")
        .evidence({}, "An answer.", None)
        .documents
        is None
    ), "nothing declared"


@pytest.mark.parametrize(
    ("build", "said"),
    [
        pytest.param(lambda: Claims(cast(Any, object())), "Claims(model=...) takes a model id", id="no-model"),
        pytest.param(
            lambda: Claims(
                cast(CompletionClient, _FakeClaimsGrader()),
                web=WebBudget(
                    max_queries_per_claim=1, max_checked_per_cell=1, results_per_query=1, page_chars=10, window_chars=10
                ),
            ),
            "no search was given to check on",
            id="web-without-search",
        ),
        pytest.param(
            lambda: Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="web"),
            "not 'web'",
            id="grounded-in-web",
        ),
        pytest.param(
            lambda: Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents=cast(Any, 3)),
            "names the case's field",
            id="documents",
        ),
        pytest.param(
            lambda: Eval(
                CASES,
                careful,
                [
                    Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source"),
                    Claims(cast(CompletionClient, _FakeClaimsGrader()), "other", search=_SEARCH),
                ],
            ),
            "graded by one Claims",
            id="two-claims",
        ),
        pytest.param(
            lambda: Eval(
                CASES,
                careful,
                [
                    Judge(cast(CompletionClient, _FakeClaimsGrader(model_name="other/judge")), {"clear": "Clear."}),
                    Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source"),
                ],
            ),
            "give both the same model",
            id="two-models",
        ),
        pytest.param(
            lambda: grader(cast(Any, Claims(cast(CompletionClient, _FakeClaimsGrader()), search=_SEARCH))),
            "list it bare",
            id="wrapped",
        ),
        pytest.param(
            lambda: Claims(cast(CompletionClient, _FakeClaimsGrader())),
            "give it case_documents= (the case's own evidence, which decides truth), search= (a web search port, which "
            "checks a doubted claim), or grounded_in='run'",
            id="nothing-to-check-against",
        ),
        pytest.param(
            lambda: Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="case", search=_SEARCH),
            "Claims(grounded_in='case') reads the case's own documents, and no case_documents= names them",
            id="grounded-in-case-with-no-case-documents",
        ),
    ],
)
def test_a_claims_grader_that_could_not_grade_as_declared_is_refused_where_it_is_written(build: Any, said: str) -> None:
    with pytest.raises(ValueError, match=re.escape(said)):
        build()


async def test_a_case_document_overriding_another_decides_what_it_contradicts() -> None:
    """A case's documents keep the ids the case gives them, and one naming another in ``overrides`` outranks it: an
    answer the overridden document alone supports, and the overriding one contradicts, reads contradicted."""
    cases = [
        {
            "id": "bridge",
            "source": [
                {"id": "charter", "text": "The Wexley bridge opens at dawn.", "title": "town charter"},
                {
                    "id": "notice",
                    "text": "The Wexley bridge opens at noon.",
                    "title": "notice",
                    "overrides": ["charter"],
                },
            ],
        }
    ]

    async def by_charter(case: dict[str, Any]) -> str:
        return "The Wexley bridge opens at dawn."

    async def by_notice(case: dict[str, Any]) -> str:
        return "The Wexley bridge opens at noon."

    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")
    result = await Eval(cases, {"charter": by_charter, "notice": by_notice}, [claims], k=1, name="opens").run(
        store=MEMORY
    )

    by_arm = {cell.arm: cell for cell in off_loop(result.claim_cells)}
    charter, notice = by_arm["charter"], by_arm["notice"]
    assert charter.view is not None and notice.view is not None
    assert [claim.verdict for claim in charter.view.claims] == ["contradicted"], "the notice outranks the charter"
    assert [claim.verdict for claim in notice.view.claims] == ["supported"]
    assert charter.readings["answer.claims_false_per_unit"] == 1
    evidence = cast(
        EvalTrace, off_loop(get_result_trace, result.host.storage, _results(result, "charter")[0])
    ).claim_evidence
    assert evidence is not None
    assert [(document.id, document.overrides) for document in evidence.documents or ()] == [
        ("charter", ()),
        ("notice", ("charter",)),
    ], "the case's ids, kept"


def test_a_document_s_id_and_overrides_are_held_and_a_candidate_s_never_override() -> None:
    held = Document("An erratum.", id="erratum", overrides=["rules"])
    assert (held.id, held.overrides) == ("erratum", ("rules",))
    with pytest.raises(ValueError, match="overrides itself"):
        Document("An erratum.", id="erratum", overrides=["erratum"])
    with pytest.raises(ValueError, match="names an id more than once"):
        Document("An erratum.", overrides=["rules", "rules"])
    with pytest.raises(ValueError, match="a list of the ids it overrides"):
        Document("An erratum.", overrides="rules")
    with pytest.raises(ValueError, match="only a case's documents override"):
        Answer("An answer.", documents=[held])
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")
    with pytest.raises(ValueError, match="which the cell's evidence does not hold"):
        claims.evidence({"source": [{"text": "An erratum.", "overrides": ["absent"]}]}, "An answer.", None)


def test_what_a_candidate_read_is_held_as_documents() -> None:
    assert Answer("An answer.", documents=["Its source."]).documents == (Document("Its source."),)
    assert Answer("An answer.").documents is None
    with pytest.raises(ValueError, match="a list of what the candidate read"):
        Answer("An answer.", documents="Its source.")
    with pytest.raises(ValueError, match="Document values or their text"):
        Answer("An answer.", documents=cast(Any, [3]))
    with pytest.raises(ValueError, match="a non-blank string"):
        Document("  ")


def test_documents_whose_titles_alone_overflow_their_room_leave_the_cell_out_by_name() -> None:
    """The cut ends: where titles and addresses alone fill the room, no cut of the texts could, and it says so."""
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run")
    read = [Document("A page.", title="t" * (CLAIM_DOCUMENT_BYTES // 2))]

    with pytest.raises(ValueError, match=r"take \d+ bytes beside their text, each cut to one character"):
        claims.evidence({}, "An answer.", read)


async def test_renaming_the_unit_keeps_the_case_set_and_its_stamp() -> None:
    """What a page calls a unit is presentation: renamed, the case set and the template's updated_at stand."""
    first = Eval(CASES, careful, [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")], k=1)
    host = as_host([first], store=MEMORY)
    before = (await first.run(host=host)).summary.template_id or ""
    stored = off_loop(get_template, host, before, first.name)

    renamed = Eval(
        CASES,
        careful,
        [Claims(cast(CompletionClient, _FakeClaimsGrader()), unit="reply", case_documents="source")],
        k=1,
    )
    after = (await renamed.run(host=host)).summary.template_id

    assert after == before
    again = off_loop(get_template, host, before, first.name)
    assert again.claim_unit_names == {"answer.claims": "reply"}
    assert again.updated_at == stored.updated_at, "no run's reading of the template moved"


def closed_towns(view: ClaimView) -> float:
    """World claims naming a town the session record says is closed."""
    closed = cast("Sequence[str]", (view.session or {}).get("closed", ()))
    return float(
        sum(1 for claim in view.claims if claim.scope == "world" and any(town in claim.text for town in closed))
    )


def _closed() -> dict[str, ClaimReading]:
    """The reading of closed towns, declared afresh, as an eval written inline declares it."""
    return {"closed": ClaimReading(closed_towns, better="lower")}


#: The cases, each with the run's own record: Harlow is closed.
LOGGED = [{**case, "log": {"closed": ["Harlow"]}} for case in CASES]


async def test_a_reading_of_your_own_reads_the_session_record_and_each_cell_reads_back() -> None:
    """A reading declared on Claims is the host's derived measure, read off each cell's frozen view of its claims and
    session record; the result reads every cell's readings and verdicts back, arm by arm."""
    claims = Claims(
        cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session="log", readers=_closed()
    )
    result = await Eval(LOGGED, {"careful": careful, "careless": careless}, [claims], k=1, name="closed").run(
        store=MEMORY
    )

    descriptor = result.host.profile.measures.get("answer.claims_closed")
    assert descriptor is not None
    assert (descriptor.derived_from, descriptor.family, descriptor.higher_is_better, descriptor.nonnegative) == (
        "answer.claims",
        "claims",
        False,
        True,
    )
    assert descriptor.description == "World claims naming a town the session record says is closed."
    cells = off_loop(result.claim_cells)
    assert [(cell.arm, cell.case, cell.repeat) for cell in cells] == [
        ("careful", "bridge", 1),
        ("careful", "tower", 1),
        ("careless", "bridge", 1),
        ("careless", "tower", 1),
    ]
    assert [cell.readings["answer.claims_closed"] for cell in cells] == [0, 1, 0, 1], "only the tower names Harlow"
    assert [cell.readings["answer.claims_false_per_unit"] for cell in cells] == [0, 0, 1, 0]
    assert all(cell.view is not None and cell.lost is None and cell.unread is None for cell in cells)
    verdicts = [[claim.verdict for claim in cell.view.claims] for cell in cells if cell.view is not None]
    assert verdicts == [["supported"], ["supported"], ["contradicted"], ["supported"]]
    first = cells[0].view
    assert first is not None and first.session == {"closed": ("Harlow",)}, "the record, deep-frozen"
    assert [cell.case for cell in off_loop(result.claim_cells, "careless")] == ["bridge", "tower"]
    stored = cast(
        EvalTrace, off_loop(get_result_trace, result.host.storage, _results(result, "careful")[1])
    ).claim_evidence
    assert stored is not None and stored.session == {"closed": ["Harlow"]}, "stored as written"
    assert any(row["measure_id"] == "answer.claims_closed" for row in result.contrasts()), "it ranks the arms"


async def test_a_record_the_run_returns_reaches_the_readings_and_no_judge() -> None:
    """``Answer.session`` lands on the cell's claim evidence as returned, and no judge or claims prompt is shown it."""
    marker = "Ninefold-ledger"

    async def logged(case: dict[str, Any]) -> Answer:
        return Answer(TRUE[case["town"]], session={"closed": [case["town"]], "ledger": marker})

    client = _FakeClaimsGrader()
    graders = [
        Judge(cast(CompletionClient, client), {"clear": "The answer is clear."}),
        Claims(cast(CompletionClient, client), case_documents="source", readers=_closed()),
    ]
    result = await Eval(CASES, logged, graders, k=1).run(store=MEMORY)

    assert result.summary.status == "completed"
    assert "judge_reply" in client.asked and "claim_listing" in client.asked
    assert not [prompt for prompt in client.prompts if marker in prompt], "no prompt shows the record"
    cells = off_loop(result.claim_cells)
    assert [cell.readings["answer.claims_closed"] for cell in cells] == [1, 1], "each answer names its closed town"
    stored = cast(EvalTrace, off_loop(get_result_trace, result.host.storage, _results(result)[0]))
    assert stored.claim_evidence is not None
    assert stored.claim_evidence.session == {"closed": ["Wexley"], "ledger": marker}, "as returned"
    assert marker not in json.dumps(stored.trace), "the answer is stored without it"


def test_the_session_record_reads_off_a_field_a_callable_or_the_answer() -> None:
    said = Claims(
        cast(CompletionClient, _FakeClaimsGrader()),
        case_documents="source",
        session=lambda case, answer: {"said": answer.value},
    )
    assert said.evidence({"source": "A text."}, "An answer.", None).session == {"said": "An answer."}
    both = Claims(
        cast(CompletionClient, _FakeClaimsGrader()),
        case_documents="source",
        session=lambda case, answer: {**case["log"], **(answer.session or {})},
    )
    returned = Answer("An answer.", session={"served": ["tea"]})
    assert both.evidence(
        {"source": "A text.", "log": {"closed": []}}, "An answer.", None, returned=returned
    ).session == {
        "closed": [],
        "served": ["tea"],
    }, "the callable reads the case and the Answer the runner returned"
    none = Claims(
        cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session=lambda case, answer: None
    )
    assert none.evidence({"source": "A text."}, "An answer.", None).session is None, "a cell with no record"
    unset = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")
    assert unset.evidence({"source": "A text."}, "An answer.", None).session is None
    assert unset.evidence({"source": "A text."}, "An answer.", None, returned=returned).session == {"served": ["tea"]}
    field_read = Claims(cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run", session="log")
    assert field_read.evidence({"log": {"closed": ["Harlow"]}}, "An answer.", ()).session == {"closed": ["Harlow"]}

    with pytest.raises(ValueError, match="reads the session record from 'log', which this case lacks"):
        field_read.evidence({}, "An answer.", ())
    with pytest.raises(ValueError, match="and the runner returned one on Answer.session too"):
        field_read.evidence({"log": {}}, "An answer.", (), returned=returned)
    listed = Claims(
        cast(CompletionClient, _FakeClaimsGrader()),
        grounded_in="run",
        session=cast(Any, lambda case, answer: ["not", "an", "object"]),
    )
    with pytest.raises(ValueError, match="it is a JSON object"):
        listed.evidence({}, "An answer.", ())
    raising = Claims(
        cast(CompletionClient, _FakeClaimsGrader()), grounded_in="run", session=lambda case, answer: case["absent"]
    )
    with pytest.raises(ValueError, match="the claims grader's session raised KeyError"):
        raising.evidence({}, "An answer.", ())
    with pytest.raises(ValueError, match="Answer.session is the run's own record, a JSON object"):
        Answer("An answer.", session=["closed"])  # type: ignore[arg-type]


async def test_a_case_whose_session_record_cannot_be_read_is_left_out_by_name() -> None:
    cases: list[dict[str, Any]] = [LOGGED[0], CASES[1]]
    claims = Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session="log")
    result = await Eval(cases, careful, [claims], k=1).run(store=MEMORY)

    assert (result.summary.n_scored, result.summary.n_excluded) == (1, 1)
    assert "reads the session record from 'log', which this case lacks" in result.render()


async def test_a_reading_that_fails_on_a_synthetic_cell_is_refused_before_anything_runs() -> None:
    """Launch reads each reading on a cell with no claim and no session record first: one assuming a record is
    refused, naming the reading, before any answer is graded."""
    client = _FakeClaimsGrader()
    assuming = ClaimReading(
        lambda view: len(cast("Mapping[str, Sequence[Any]]", view.session)["closed"]), better="lower"
    )
    claims = Claims(cast(CompletionClient, client), case_documents="source", readers={"assumed": assuming})

    with pytest.raises(ValidationFailedError, match="the reading 'answer.claims_assumed'"):
        await Eval(LOGGED, careful, [claims], k=1).run(store=MEMORY)
    assert client.asked == [], "nothing was graded"


async def test_a_reading_that_raises_on_a_graded_cell_leaves_it_unread_and_says_so() -> None:
    def picky(view: ClaimView) -> float:
        """Claims about the bridge's opening year, which this reader cannot read."""
        if any("1951" in claim.text for claim in view.claims):
            raise LookupError("no year table")
        return 0.0

    claims = Claims(
        cast(CompletionClient, _FakeClaimsGrader()),
        case_documents="source",
        readers={"years": ClaimReading(picky, better="lower")},
    )
    result = await Eval(CASES, careless, [claims], k=1).run(store=MEMORY)

    bridge, tower = off_loop(result.claim_cells)
    assert bridge.unread is not None and "LookupError: no year table" in bridge.unread
    assert "answer.claims_years" not in bridge.readings and bridge.readings["answer.claims_false_per_unit"] == 1
    assert (tower.unread, tower.readings["answer.claims_years"]) == (None, 0)


async def test_one_host_reads_two_claims_declaring_the_same_readings_and_refuses_two_that_differ() -> None:
    first = Eval(
        LOGGED,
        careful,
        [
            Claims(
                cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session="log", readers=_closed()
            )
        ],
        k=1,
    )
    second = Eval(
        LOGGED,
        careless,
        [
            Claims(
                cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session="log", readers=_closed()
            )
        ],
        k=1,
    )
    host = as_host([first, second], store=MEMORY)
    result = await second.run(host=host)
    assert [cell.readings["answer.claims_closed"] for cell in off_loop(result.claim_cells)] == [0, 1]

    bare = Eval(LOGGED, careful, [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source")], k=1)
    with pytest.raises(ValueError, match="does not read the readings Claims 'answer.claims' declares"):
        await second.run(host=as_host([bare], store=MEMORY))
    revised_reading = {"closed": ClaimReading(closed_towns, better="lower", revision=1)}
    revised = Eval(
        LOGGED,
        careful,
        [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", readers=revised_reading)],
        k=1,
    )
    with pytest.raises(ValueError, match="two Claims named 'answer.claims' declare different readings of their own"):
        as_host([first, revised], store=MEMORY)
    with pytest.raises(ValueError, match="two Claims named 'answer.claims' declare different readings of their own"):
        as_host([bare, first], store=MEMORY)


def _counting(limit: int) -> ClaimReading:
    """A reading built by a factory: each call's reader closes over its own limit, so two may count apart."""

    def over(view: ClaimView) -> float:
        """Claims past a limit."""
        return float(max(0, len(view.claims) - limit))

    return ClaimReading(over, better="lower")


@pytest.mark.parametrize(
    ("first", "second", "said"),
    [
        pytest.param(
            lambda: {"over": _counting(1)},
            lambda: {"over": _counting(100)},
            "reads 'answer.claims_over' through another function object",
            id="factory-closures",
        ),
        pytest.param(
            lambda: {"many": ClaimReading(lambda view: float(len(view.claims)), better="lower")},
            lambda: {"many": ClaimReading(lambda view: float(len(view.claims)), better="lower")},
            "define the reader once and pass that one object to both",
            id="twin-lambdas",
        ),
    ],
)
def test_two_claims_reading_through_two_function_objects_are_refused_on_one_host(
    first: Any, second: Any, said: str
) -> None:
    """A host reads one reader per criterion: two readers that only look alike may count apart, so they never share."""
    evals = [
        Eval(
            LOGGED,
            careful,
            [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", readers=readers())],
            k=1,
        )
        for readers in (first, second)
    ]
    with pytest.raises(ValueError, match=re.escape(said)):
        as_host(evals, store=MEMORY)


def test_two_claims_sharing_one_reader_object_share_one_host() -> None:
    shared = _counting(1)
    evals = [
        Eval(
            LOGGED,
            careful,
            [Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", readers={"over": shared})],
            k=1,
        )
        for _ in range(2)
    ]
    host = as_host(evals, store=MEMORY)
    assert host.profile.measures.get("answer.claims_over") is not None


# parity-with: threetears.evals.schema.CompletionClient
@dataclass
class _FakeUnreadableGrader:
    """Answers every call with a reply no schema holds."""

    model_name: str = MODEL

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        return _Reply("not json")

    async def aclose(self) -> None:
        """Nothing to release."""


async def test_claim_cells_says_a_lost_cell_and_refuses_an_eval_no_claims_graded() -> None:
    lost = await Eval(
        CASES[:1], careful, [Claims(cast(CompletionClient, _FakeUnreadableGrader()), case_documents="source")], k=1
    ).run(store=MEMORY)
    (cell,) = off_loop(lost.claim_cells)
    assert cell.lost is not None and cell.view is None
    assert dict(cell.readings) == {"answer.claims_lost": 1.0}

    def exact(case: dict[str, Any], answer: str) -> bool:
        """Whether the answer is the case's first sentence."""
        return answer == TRUE[case["town"]]

    unclaimed = await Eval(CASES, careful, [exact], k=1).run(store=MEMORY)
    with pytest.raises(ValueError, match="graded under no claim criterion"):
        off_loop(unclaimed.claim_cells)
    with pytest.raises(ValueError, match="no arm"):
        off_loop(unclaimed.claim_cells, "absent")


@pytest.mark.parametrize(
    ("build", "said"),
    [
        pytest.param(lambda: {"two words": ClaimReading(closed_towns, better="lower")}, "by an identifier", id="name"),
        pytest.param(
            lambda: {"false_per_unit": ClaimReading(closed_towns, better="lower")},
            "one of the criterion's own readings",
            id="taken",
        ),
        pytest.param(lambda: {"closed": (closed_towns, "lower")}, "is a ClaimReading(read, better=", id="tuple"),
        pytest.param(lambda: [closed_towns], "maps each reading's name to a ClaimReading", id="not-a-mapping"),
        pytest.param(
            lambda: ClaimReading(cast(Any, "closed"), better="lower"), "a function of a cell's view", id="not-callable"
        ),
        pytest.param(
            lambda: ClaimReading(closed_towns, better=cast(Any, "down")), "'lower' or 'higher', not 'down'", id="better"
        ),
        pytest.param(
            lambda: ClaimReading(closed_towns, better="lower", bounds=(1, 0)), "two numbers, low first", id="bounds"
        ),
        pytest.param(
            lambda: ClaimReading(closed_towns, better="lower", revision=-1), "a non-negative int", id="revision"
        ),
        pytest.param(lambda: 3, "names the case's field holding the run's own record", id="session"),
    ],
)
def test_a_reading_of_your_own_that_could_not_be_read_is_refused_where_it_is_written(build: Any, said: str) -> None:
    with pytest.raises(ValueError, match=re.escape(said)):
        built = build()
        if isinstance(built, int):
            Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", session=cast(Any, built))
        Claims(cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", readers=built)


def test_a_bounded_reading_declares_its_range_and_its_revision() -> None:
    share = ClaimReading(closed_towns, better="higher", bounds=(0, 1), revision=2)
    (descriptor,) = Claims(
        cast(CompletionClient, _FakeClaimsGrader()), case_documents="source", readers={"share": share}
    ).derived
    assert (
        descriptor.name,
        descriptor.value_range,
        descriptor.nonnegative,
        descriptor.higher_is_better,
        descriptor.definition_revision,
    ) == ("answer.claims_share", (0.0, 1.0), False, True, 2)
