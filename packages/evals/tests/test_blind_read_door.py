"""The blind read's host door: the actions a host's agent or page drives, onto the one core.

Pinned here, each as the refusal it is and not only as a happy path:

- the draw takes no seed: the parameter does not exist, two draws over one population take two orders, and the line
  says how many were drawn before;
- the sheet and every line while the read is open give a rater nothing that unblinds: no arm, run, result or case
  id, no judge score, no label key, no count of who preferred what;
- a person's answer is recorded only when the host attests the caller relaying it for that person: with no check, or
  a check that declines, it is refused (403) and nothing is written; an attested one is the host's name for them;
- a model's answers enter a read only from inside the read's own review job: outside any job, inside another, or
  naming a model the read did not declare, they are refused (403) and nothing is written; the review job keeps them,
  named by the declared reviewer; a job that fails to start leaves the read free for the next review;
- a reviewer that is the judge's own model is refused at the draw;
- close stores the closed read before it writes a rating, so an answer landing meanwhile refuses it and no rating
  exists for a read still open; a rating write that fails reaches the caller, and closing again writes the rest;
- close writes each answer as a rating (a person's as theirs, naming the read and the relaying caller), refuses
  later answers, and a read closed before its planned length reads its preference by the anytime test;
- a closed read's checks are served as counts (#1208): the confusion counts or the 1-5 cross-table, the agreed count,
  on pass/fail the catch rate and the false-fail rate each with its exact interval, and a plain word where one side
  gave a single verdict or a rate cannot exist; no kappa, bar, tier or results-needed figure;
- a criterion reworded since it was judged is never shown under its new wording: the draw leaves such results out,
  and with none left refuses, naming the edit;
- no response field is named with a word kept internal (anchor, standing, tier, ordinal), read off every response
  populated at every depth and off every field its model declares.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from dataclasses import replace
from typing import Any, Literal

import pytest

from threetears.evals.actions import Caller, MountedTool, eval_catalogue, standard_tools
from threetears.evals.kernel.job_context import job_running
from threetears.evals.kernel.errors import EvalServiceError, StorageError
from threetears.evals.ops.analysis import CampaignChanges, campaign_update
from threetears.evals.ops.blind_reads import (
    BlindReadLine,
    BlindReadListing,
    blind_read_answer,
    blind_read_close,
    blind_read_create,
    blind_read_get,
    keep_review,
)
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import JobsStarted, job_cancel
from threetears.evals.schema import (
    CalibrationRating,
    DocumentStore,
    JudgedArtifact,
    JudgeEvidence,
    RubricDim,
    label_key_of,
)
from threetears.evals.schema.blind_read import (
    BlindAgreement,
    BlindAnswer,
    BlindRead,
    BlindReadReport,
    BlindReview,
    BlindReviewerCheck,
    BlindSheet,
    BlindVerdict,
    BlindVerdictTable,
)
from threetears.evals.quick.blind import blind_read_html
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.sheet_conformance_support import SheetConformanceFailure, check_sheet_renderer
from packages.evals.tests.factories import make_eval_trace, make_rubric_dim
from packages.evals.tests.fixtured_client import FixturedClient
from packages.evals.tests.fixtures.courierhost import (
    COURIER_DISPATCH_DESK,
    COURIER_SCOPE,
    courier_attests,
    courier_sheet_page,
)
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_JUDGED_DIMENSION
from packages.evals.tests.fixtures.toyhost.run import toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, OpsFixture, ops_fixture, settled

PERSON = "ana@example.com"
REVIEWER = "reviewer/other-model"
JUDGE_SERVED = "judge/served-toy"
DIM = RubricDim(
    name=TOYHOST_JUDGED_DIMENSION,
    description="The extracted fields keep the invoice's layout.",
    scale="ordinal",
    scoring_guide={"5": "every field where the invoice has it"},
)

#: Words a response field never carries (IA 2.1): kept for internal names, or ruled to mean something else.
INTERNAL_WORDS = ("anchor", "standing", "tier", "ordinal_", "null")


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """The host's check: it vouches for :data:`CALLER` relaying anyone through ``blind_read_answer``."""
    return person.lower() if (caller, operation) == (CALLER.identity, "blind_read_answer") else None


def _with(host: OpsHost, **changes: Any) -> OpsHost:
    launch = host.launch
    return replace(host, launch=replace(launch, eval_host=replace(launch.eval_host, **changes)))


def _world(
    *, reviewer_reply: str | None = None, store: DocumentStore | None = None
) -> tuple[OpsHost, OpsFixture, list[FixturedClient]]:
    """The toy corpus campaign made readable blind: its results judged with label keys and stored evidence, its
    criterion catalogued, its first arm the control; a host attesting :data:`CALLER` for anyone.

    ``reviewer_reply`` is what every model call answers, where a test reads with a model.
    """
    fixture = off_loop(ops_fixture, store=store)
    eval_host = fixture.host.eval_host
    storage = eval_host.storage
    off_loop(storage.save_rubric_dim, make_rubric_dim(scope_id=TOYHOST_SCOPE, key=DIM.name, dim=DIM))
    sorted_cases: dict[str, int] = {}
    arms: dict[str, int] = {}
    for run_id in fixture.campaign.run_ids:
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            case = sorted_cases.setdefault(result.test_case_id, len(sorted_cases) + 1)
            arm = arms.setdefault(result.variant_key, len(arms) + 1)
            evidence = JudgeEvidence(
                case_material=f"an invoice of {case} lines",
                artifact=f"layout {'kept' if arm == 1 else 'lost'} on {case} lines, try {result.k_iteration}",
            )
            key = label_key_of(evidence, DIM)
            scores = [
                score.model_copy(
                    update={
                        "output_fingerprint": key.output_fingerprint,
                        "criterion_fingerprint": key.criterion_fingerprint,
                        "served_model": JUDGE_SERVED,
                    }
                )
                if score.dim == DIM.name
                else score
                for score in result.rubric_scores
            ]
            trace = make_eval_trace(
                result_id=result.id,
                scope_id=TOYHOST_SCOPE,
                eval_run_id=run_id,
                judge_evidence=evidence,
                judged_artifact=JudgedArtifact.DOCUMENT,
            )
            off_loop(
                storage.save_eval_result, result.model_copy(update={"rubric_scores": scores, "has_trace": True}), trace
            )
    off_loop(
        campaign_update,
        eval_host,
        fixture.campaign.id,
        CampaignChanges(control_from_run_id=fixture.campaign.run_ids[0]),
        TOYHOST_SCOPE,
        updated_by=CALLER.identity,
    )
    built: list[FixturedClient] = []

    def clients(role: str, model: str | None, *, temperature: float | None = None) -> FixturedClient:
        client = FixturedClient(reviewer_reply or "{}")
        built.append(client)
        return client

    host = _with(fixture.host, attests_person=_attests, clients=clients)
    return host, fixture, built


def _candidate(host: OpsHost, fixture: OpsFixture) -> str:
    read = off_loop(
        blind_read_create, host.eval_host, TOYHOST_SCOPE, created_by="probe", campaign_id=fixture.campaign.id
    )
    control = read.arms[0].key
    held = {
        result.variant_key
        for run_id in fixture.campaign.run_ids
        for result in off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
    }
    (candidate,) = held - {control}
    return candidate


def _evals() -> MountedTool:
    return {tool.name: tool for tool in eval_catalogue().mount_all(standard_tools())}["evals"]


async def _call(host: OpsHost, action: str, caller: Caller = CALLER, **params: Any) -> Any:
    return await _evals().call({"action": action, **params}, host=host, caller=caller)


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _schema_fields(model: type[Any]) -> set[str]:
    """Every field name a response model can carry, at every depth: its JSON schema's properties and its $defs'."""
    schema = model.model_json_schema()
    shapes = [schema, *schema.get("$defs", {}).values()]
    return {name for shape in shapes for name in shape.get("properties", {})}


def _stored(host: OpsHost, read_id: str) -> tuple[BlindRead, str]:
    read, etag = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None and etag is not None
    return read, etag


def _ratings(host: OpsHost, read: BlindRead) -> list[CalibrationRating]:
    return [
        rating
        for result_id in dict.fromkeys(output.result_id for item in read.items for output in item.outputs)
        for rating in off_loop(host.eval_host.storage.query_calibration_ratings, TOYHOST_SCOPE, result_id=result_id)
    ]


def _unblinding(read: BlindRead, sheet: Any) -> list[str]:
    """What in ``sheet`` (the action's JSON, read at every depth) would pair an output with its arm."""
    text = json.dumps(sheet)
    forbidden = {
        *(arm.key for arm in read.arms),
        *(run_id for arm in read.arms for run_id in arm.run_ids),
        *(output.result_id for item in read.items for output in item.outputs),
        *(item.case_id for item in read.items),
        *(output.output_fingerprint for item in read.items for output in item.outputs),
        *(fp for item in read.items for output in item.outputs for fp in output.criterion_fingerprints.values()),
    }
    leaked = [value for value in forbidden if value in text]
    keys = _keys(sheet)
    leaked += sorted(key for key in keys if any(word in key for word in ("fingerprint", "tally")))
    leaked += sorted(key for key in keys if key.endswith("_id") and key != "read_id")
    leaked += sorted({"score", "scores", "prefer", "control", "candidate", "arm", "arms", "rater", "raters"} & keys)
    return leaked


async def _pair_read(host: OpsHost, fixture: OpsFixture, **params: Any) -> dict[str, Any]:
    outcome = await _call(
        host, "blind_read_create", campaign_id=fixture.campaign.id, candidate=_candidate(host, fixture), **params
    )
    assert not outcome.is_error, outcome.text
    assert outcome.structured is not None
    return dict(outcome.structured)


# --- the draw --------------------------------------------------------------------------------------------------


async def test_the_draw_takes_no_seed_and_a_second_draw_over_the_same_outputs_takes_another_order() -> None:
    host, fixture, _ = _world()

    seeded = await _call(
        host, "blind_read_create", campaign_id=fixture.campaign.id, candidate=_candidate(host, fixture), seed=7
    )
    first = await _pair_read(host, fixture)
    second = await _pair_read(host, fixture)

    assert seeded.is_error, "a caller cannot choose the order"
    assert (first["earlier_reads"], second["earlier_reads"]) == (0, 1)
    assert first["read_id"] != second["read_id"]
    one = off_loop(host.eval_host.storage.load_blind_read_with_etag, first["read_id"], TOYHOST_SCOPE)[0]
    two = off_loop(host.eval_host.storage.load_blind_read_with_etag, second["read_id"], TOYHOST_SCOPE)[0]
    assert one is not None and two is not None
    assert one.draw.population_digest == two.draw.population_digest
    assert [item.case_id for item in one.items] != [item.case_id for item in two.items]


async def test_a_stored_read_s_seed_is_reproduced_from_what_it_states() -> None:
    """The recipe is a contract: a seed derived any other way could not draw a stored read's order again."""
    host, fixture, _ = _world()
    for expected_earlier in (0, 1):
        line = await _pair_read(host, fixture)
        read, _ = _stored(host, line["read_id"])
        arms = "|".join(sorted(f"{arm.role}:{arm.key}" for arm in read.arms))
        said = f"blind-read-seed|{read.draw.population_digest}|{arms}|{line['earlier_reads']}"
        assert line["earlier_reads"] == expected_earlier
        assert read.draw.seed == int(hashlib.sha256(said.encode()).hexdigest()[:15], 16)


def _counted_scope_reads(host: OpsHost, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each read of every blind read in the scope, as it is made."""
    storage = host.eval_host.storage
    query = storage.query_blind_reads
    made: list[str] = []

    def counted(scope_id: str, **asked: Any) -> list[BlindRead]:
        made.append(scope_id)
        return query(scope_id, **asked)

    monkeypatch.setattr(storage, "query_blind_reads", counted)
    return made


async def test_answering_reading_reviewing_and_closing_a_read_load_no_other_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, fixture, _ = _world(reviewer_reply=_reply())
    await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]])
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    read, _ = _stored(host, created.structured["read_id"])
    scope_reads = _counted_scope_reads(host, monkeypatch)

    answered = await _call(
        host, "blind_read_answer", read_id=read.id, item=read.items[0].item, person=PERSON, skip=True
    )
    got = await _call(host, "blind_read_get", read_id=read.id)
    started = await _call(host, "blind_read_review", read_id=read.id)
    reviewed = await settled(host, started.structured["jobs"][0]["job_id"])
    closed = await _call(host, "blind_read_close", read_id=read.id)

    assert reviewed.result is not None
    lines = [answered.structured, got.structured, reviewed.result, closed.structured]
    assert [line["earlier_reads"] for line in lines] == [1, 1, 1, 1], "each still says how many came before"
    assert scope_reads == []


async def test_a_read_stored_with_no_count_of_earlier_reads_still_says_how_many_came_before() -> None:
    host, fixture, _ = _world()
    first = await _pair_read(host, fixture)
    second = await _pair_read(host, fixture)
    for line in (first, second):
        read, etag = _stored(host, line["read_id"])
        document = read.to_dict()
        assert document.pop("earlier_reads") == line["earlier_reads"], "the control: a new read stores its count"
        older = BlindRead.from_dict(document)
        assert "earlier_reads" not in older.to_dict(), "one stored without it is written back without it"
        off_loop(host.eval_host.storage.save_blind_read, older, if_match=etag)

    got = [(await _call(host, "blind_read_get", read_id=line["read_id"])).structured for line in (first, second)]
    listed = (await _call(host, "blind_reads_list")).structured["reads"]

    assert [line["earlier_reads"] for line in got] == [0, 1]
    said = {line["read_id"]: line["earlier_reads"] for line in listed}
    assert (said[first["read_id"]], said[second["read_id"]]) == (0, 1)


async def test_the_listing_is_read_a_page_at_a_time_and_loads_only_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    host, fixture, _ = _world()
    of_campaign = [(await _pair_read(host, fixture))["read_id"] for _ in range(3)]
    of_runs = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]])
    every = [read.id for read in off_loop(host.eval_host.storage.query_blind_reads, TOYHOST_SCOPE)]
    scope_reads = _counted_scope_reads(host, monkeypatch)

    walked: list[list[str]] = []
    asked: dict[str, Any] = {"limit": 2}
    while True:
        page = await _call(host, "blind_reads_list", **asked)
        assert not page.is_error, page.text
        walked.append([line["read_id"] for line in page.structured["reads"]])
        if page.structured["next"] is None:
            break
        asked["cursor"] = page.structured["next"]
    whole = await _call(host, "blind_reads_list", limit=len(every))
    narrowed = await _call(host, "blind_reads_list", campaign_id=fixture.campaign.id, limit=5)
    rest = await _call(
        host, "blind_reads_list", campaign_id=fixture.campaign.id, limit=5, cursor=narrowed.structured["next"]
    )
    widened = await _call(host, "blind_reads_list", limit=2, cursor=narrowed.structured["next"])

    assert set(of_campaign) | {of_runs.structured["read_id"]} <= set(every)
    assert [len(page) for page in walked[:-1]] == [2] * (len(walked) - 1) and len(walked) > 1
    assert [read_id for page in walked for read_id in page] == every, "oldest first, each read once"
    assert (len(whole.structured["reads"]), whole.structured["next"]) == (len(every), None), "a full last page ends it"
    drawn = [line["read_id"] for page in (narrowed, rest) for line in page.structured["reads"]]
    assert set(of_campaign) <= set(drawn) and of_runs.structured["read_id"] not in drawn
    assert rest.structured["next"] is None and len(drawn) == len(set(drawn))
    assert widened.is_error and "other filters (campaign_id)" in widened.text
    assert scope_reads == []


async def test_an_exploratory_campaign_s_reference_is_what_a_pair_read_draws_a_candidate_against() -> None:
    host, fixture, _ = _world()
    run_of: dict[str, str] = {}
    for run_id in fixture.campaign.run_ids:
        for result in off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            run_of.setdefault(result.variant_key, run_id)
    (reference, reference_run), (candidate, candidate_run) = run_of.items()
    created = await _call(
        host,
        "campaign_create",
        name="screen",
        subject_id=fixture.campaign.subject_id,
        behavior=fixture.campaign.behavior,
        aspects=[{"label": fixture.campaign.behavior, "run_ids": list(fixture.campaign.run_ids)}],
        exploratory=True,
    )
    assert not created.is_error, created.text
    screen = created.structured["id"]

    unnamed = await _call(host, "blind_read_create", campaign_id=screen, candidate=candidate)
    named = await _call(
        host,
        "campaign_update",
        campaign_id=screen,
        campaign_arms=[
            {"label": "C", "reference": True, "from_run_ids": [reference_run]},
            {"label": "V+", "from_run_ids": [candidate_run]},
        ],
    )
    drawn = await _call(host, "blind_read_create", campaign_id=screen, candidate="V+")

    assert unnamed.is_error and "reference: true" in unnamed.text, unnamed.text
    assert not named.is_error, named.text
    assert not drawn.is_error, drawn.text
    read, _ = _stored(host, drawn.structured["read_id"])
    assert [(arm.key, arm.role) for arm in read.arms] == [(reference, "control"), (candidate, "candidate")]


async def _two_aspects(host: OpsHost, fixture: OpsFixture) -> tuple[str, dict[str, list[str]]]:
    """An exploratory screen over two aspects on two templates, each holding a run of the reference (C) and of the
    candidate (S): the toy campaign's runs are the top-up aspect's, and a copy of each, with its results judged alike,
    is the story aspect's. Returns the screen's id and each aspect's runs."""
    storage = host.eval_host.storage
    templates = {"top-up": "tpl-top-up", "story": "tpl-story"}
    for template_id in templates.values():
        off_loop(storage.save_template, toyhost_template().model_copy(update={"id": template_id}))
    runs: dict[str, list[str]] = {"top-up": [], "story": []}
    arm_run: dict[str, str] = {}
    for run_id in fixture.campaign.run_ids:
        run = off_loop(storage.load_eval_run, run_id, TOYHOST_SCOPE)
        assert run is not None
        off_loop(storage.save_eval_run, run.model_copy(update={"template_id": templates["top-up"]}))
        copy_id = f"{run_id[:-4]}5ory"
        off_loop(storage.save_eval_run, run.model_copy(update={"id": copy_id, "template_id": templates["story"]}))
        held = off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
        evidence = off_loop(storage.load_judge_evidence, [result.id for result in held], TOYHOST_SCOPE)
        for result in held:
            arm_run.setdefault(result.variant_key, run_id)
            copied = result.model_copy(update={"id": f"{result.id}-story", "eval_run_id": copy_id})
            trace = make_eval_trace(
                result_id=copied.id,
                scope_id=TOYHOST_SCOPE,
                eval_run_id=copy_id,
                judge_evidence=evidence[result.id],
                judged_artifact=JudgedArtifact.DOCUMENT,
            )
            off_loop(storage.save_eval_result, copied, trace)
        runs["top-up"].append(run_id)
        runs["story"].append(copy_id)
    (reference_run, candidate_run) = arm_run.values()
    created = await _call(
        host,
        "campaign_create",
        name="caveat screen",
        subject_id=fixture.campaign.subject_id,
        behavior=fixture.campaign.behavior,
        aspects=[
            {"label": "top-up", "template_id": templates["top-up"], "run_ids": runs["top-up"]},
            {"label": "story", "short_name": "Story arc", "template_id": templates["story"], "run_ids": runs["story"]},
        ],
        exploratory=True,
    )
    assert not created.is_error, created.text
    screen = str(created.structured["id"])
    named = await _call(
        host,
        "campaign_update",
        campaign_id=screen,
        campaign_arms=[
            {"label": "C", "reference": True, "from_run_ids": [reference_run]},
            {"label": "S", "from_run_ids": [candidate_run]},
        ],
    )
    assert not named.is_error, named.text
    return screen, runs


async def test_a_campaign_read_over_aspects_of_two_templates_is_narrowed_to_the_aspect_named() -> None:
    host, fixture, _ = _world()
    screen, runs = await _two_aspects(host, fixture)

    unnamed = await _call(host, "blind_read_create", campaign_id=screen, candidate="S")
    top_up = await _call(host, "blind_read_create", campaign_id=screen, candidate="S", read_aspect="top-up")
    story = await _call(host, "blind_read_create", campaign_id=screen, candidate="S", read_aspect="Story arc")
    unknown = await _call(host, "blind_read_create", campaign_id=screen, candidate="S", read_aspect="journal")
    no_campaign = await _call(host, "blind_read_create", run_ids=runs["top-up"][:1], read_aspect="top-up")

    assert unnamed.is_error and "2 templates" in unnamed.text, unnamed.text
    assert "(read_aspect): 'top-up', 'story'" in unnamed.text, unnamed.text
    for drawn, aspect in ((top_up, "top-up"), (story, "story")):
        assert not drawn.is_error, drawn.text
        read, _ = _stored(host, drawn.structured["read_id"])
        assert sorted(run_id for arm in read.arms for run_id in arm.run_ids) == sorted(runs[aspect])
        assert [arm.role for arm in read.arms] == ["control", "candidate"]
        assert {output.run_id for item in read.items for output in item.outputs} <= set(runs[aspect])
        assert read.name.endswith(f"aspect {aspect}"), "the read names the aspect by its label, however it was named"
    assert unknown.is_error and "no aspect 'journal'" in unknown.text and "'story'" in unknown.text, unknown.text
    assert no_campaign.is_error and "an aspect is part of a campaign" in no_campaign.text, no_campaign.text


async def test_a_reviewer_that_is_the_judge_s_own_model_is_refused_at_the_draw() -> None:
    host, fixture, _ = _world()

    outcome = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=JUDGE_SERVED)

    assert outcome.is_error and "judge's own model" in outcome.text, outcome.text
    assert off_loop(host.eval_host.storage.query_blind_reads, TOYHOST_SCOPE) == []


# --- the sheet gives nothing away ------------------------------------------------------------------------------


async def test_the_sheet_holds_no_id_score_label_key_or_tally_that_would_unblind_a_rater() -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None
    first = read.items[0]
    answered = await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"{output.slot}/{DIM.name}": "4" for output in first.outputs},
        prefer="A",
    )
    assert not answered.is_error, answered.text

    sheet = await _call(host, "blind_read_sheet", read_id=read.id, rater=PERSON)

    assert not sheet.is_error, sheet.text
    assert sheet.structured["items"] and all(item["outputs"] for item in sheet.structured["items"])
    assert _unblinding(read, sheet.structured) == [], "the sheet names nothing that pairs an output with its arm"
    assert sheet.structured["answered"] == [first.item], "the rater's own progress, and nobody's answers"
    for open_line in (answered.structured, (await _call(host, "blind_read_get", read_id=read.id)).structured):
        assert open_line["checks"] == [] and open_line["preferences"] == [], "no reading while the read is open"
        assert open_line["raters"] == [
            {"rater": PERSON, "made_by": "person", "sample": "random", "answered": 1, "skipped": 0, "partial": 0}
        ]


async def test_no_response_field_carries_a_word_kept_internal() -> None:
    """Every response the door returns, each populated at every depth it has (a sheet with items and outputs, a closed
    line with raters, checks, preferences and a model's reading), and every field its model could carry."""
    host, fixture, _ = _world(reviewer_reply=_reply())
    created = await _pair_read(host, fixture, reviewer=REVIEWER)
    read, _ = _stored(host, created["read_id"])
    candidate = next(arm.key for arm in read.arms if arm.role == "candidate")
    pairs = [item for item in read.items[: read.draw.planned_items] if len(item.outputs) == 2]
    answers = []
    for item in pairs[:6]:
        slot = next(output.slot for output in item.outputs if output.arm == candidate)
        answers.append(
            await _call(
                host,
                "blind_read_answer",
                read_id=read.id,
                item=item.item,
                person=PERSON,
                verdicts={f"{output.slot}/{DIM.name}": "4" if output.slot == slot else "2" for output in item.outputs},
                prefer=slot,
            )
        )
    sheet = await _call(host, "blind_read_sheet", read_id=read.id, rater=PERSON)
    started = await _call(host, "blind_read_review", read_id=read.id)
    assert not started.is_error, started.text
    (handle,) = started.structured["jobs"]
    status = await settled(host, handle["job_id"])
    assert status.status == "completed", status
    got = await _call(host, "blind_read_get", read_id=read.id)
    closed = await _call(host, "blind_read_close", read_id=read.id)
    listing = await _call(host, "blind_reads_list")
    responses = [created, *(answer.structured for answer in answers), sheet.structured, started.structured]
    responses += [status.result, got.structured, closed.structured, listing.structured]

    assert not closed.is_error, closed.text
    line = closed.structured
    assert sheet.structured["items"] and all(item["outputs"] for item in sheet.structured["items"])
    assert {rater["made_by"] for rater in line["raters"]} == {"person", "model"}
    assert line["checks"] and line["preferences"] and line["reviews"], "the nested shapes are walked populated"
    assert _unblinding(read, sheet.structured) == [], "a populated sheet names nothing that pairs an output with an arm"
    fields = {key for response in responses for key in _keys(response)}
    assert "sample" in fields
    assert not [field for field in fields if any(word in field for word in INTERNAL_WORDS)], sorted(fields)
    # A field a response could carry but this read left empty (a pass/fail criterion's table) is read off its model.
    declared = {
        field for model in (BlindReadLine, BlindReadListing, BlindSheet, JobsStarted) for field in _schema_fields(model)
    }
    assert "table" in declared and "reviewer_checks" in declared
    assert not [field for field in declared if any(word in field for word in INTERNAL_WORDS)], sorted(declared)


# --- a sitting: several candidates on one sheet ---------------------------------------------------------------


def _sitting_attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """A host vouching for :data:`CALLER` relaying a read's answers and a sitting's."""
    relayed = ("blind_read_answer", "blind_read_sitting_answer")
    return person.lower() if caller == CALLER.identity and operation in relayed else None


async def _three_arms(host: OpsHost, fixture: OpsFixture) -> str:
    """An exploratory screen of a reference (C) and two candidates (S1, S2): the toy campaign's two runs, and a copy of
    the candidate's run as a second candidate whose outputs differ, judged alike. Returns the screen's id."""
    storage = host.eval_host.storage
    arm_run: dict[str, str] = {}
    for run_id in fixture.campaign.run_ids:
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            arm_run.setdefault(result.variant_key, run_id)
    (reference_run, candidate_run) = arm_run.values()
    run = off_loop(storage.load_eval_run, candidate_run, TOYHOST_SCOPE)
    assert run is not None
    second_run = f"{candidate_run[:-4]}5ec2"
    off_loop(storage.save_eval_run, run.model_copy(update={"id": second_run}))
    held = off_loop(storage.query_eval_results_by_run, candidate_run, TOYHOST_SCOPE)
    shown = off_loop(storage.load_judge_evidence, [result.id for result in held], TOYHOST_SCOPE)
    for result in held:
        evidence = JudgeEvidence(
            case_material=shown[result.id].case_material, artifact=f"{shown[result.id].artifact}, redrawn"
        )
        key = label_key_of(evidence, DIM)
        scores = [
            score.model_copy(
                update={
                    "output_fingerprint": key.output_fingerprint,
                    "criterion_fingerprint": key.criterion_fingerprint,
                }
            )
            if score.dim == DIM.name
            else score
            for score in result.rubric_scores
        ]
        copied = result.model_copy(
            update={
                "id": f"{result.id}-s2",
                "eval_run_id": second_run,
                "variant_key": "5" * 64,
                "rubric_scores": scores,
            }
        )
        trace = make_eval_trace(
            result_id=copied.id,
            scope_id=TOYHOST_SCOPE,
            eval_run_id=second_run,
            judge_evidence=evidence,
            judged_artifact=JudgedArtifact.DOCUMENT,
        )
        off_loop(storage.save_eval_result, copied, trace)
    runs = [*fixture.campaign.run_ids, second_run]
    created = await _call(
        host,
        "campaign_create",
        name="caveat screen",
        subject_id=fixture.campaign.subject_id,
        behavior=fixture.campaign.behavior,
        aspects=[{"label": fixture.campaign.behavior, "run_ids": runs}],
        exploratory=True,
    )
    assert not created.is_error, created.text
    screen = str(created.structured["id"])
    named = await _call(
        host,
        "campaign_update",
        campaign_id=screen,
        campaign_arms=[
            {"label": "C", "reference": True, "from_run_ids": [reference_run]},
            {"label": "S1", "from_run_ids": [candidate_run]},
            {"label": "S2", "from_run_ids": [second_run]},
        ],
    )
    assert not named.is_error, named.text
    return screen


async def _sat(host: OpsHost, fixture: OpsFixture) -> list[BlindRead]:
    """A sitting drawn over the screen's two candidates: its reads, in the order the candidates were named."""
    screen = await _three_arms(host, fixture)
    drawn = await _call(host, "blind_read_sitting_create", campaign_id=screen, candidates=["S1", "S2"])
    assert not drawn.is_error, drawn.text
    return [_stored(host, line["read_id"])[0] for line in drawn.structured["reads"]]


async def test_a_sitting_reads_each_candidate_against_the_control_on_its_own_share_of_the_cases() -> None:
    host, fixture, _ = _world()
    screen = await _three_arms(host, fixture)

    drawn = await _call(host, "blind_read_sitting_create", campaign_id=screen, candidates=["S1", "S2"])
    one = await _call(host, "blind_read_sitting_create", campaign_id=screen, candidates=["S1", "S1"])

    assert not drawn.is_error, drawn.text
    reads = [_stored(host, line["read_id"])[0] for line in drawn.structured["reads"]]
    assert drawn.structured["read_ids"] == sorted(read.id for read in reads)
    assert [[arm.role for arm in read.arms] for read in reads] == [["control", "candidate"]] * 2
    assert reads[0].arms[0] == reads[1].arms[0] and reads[0].arms[1].key != reads[1].arms[1].key
    cases = [{item.case_id for item in read.items} for read in reads]
    assert not cases[0] & cases[1], "each case is shown once in the sitting"
    assert abs(len(cases[0]) - len(cases[1])) <= 1 and min(map(len, cases)) >= 1
    assert len({read.name for read in reads}) == 1, "one name, which says nothing of the candidates"
    assert one.is_error and "two candidates or more" in one.text, one.text


async def test_a_sitting_unblinds_nothing_and_an_answer_through_it_lands_on_the_read_that_holds_its_item() -> None:
    host, fixture, _ = _world()
    reads = await _sat(host, fixture)
    ids = [read.id for read in reads]
    relaying = _with(host, attests_person=_sitting_attests)

    sheet = await _call(relaying, "blind_read_sitting", read_ids=ids, rater=PERSON)
    assert not sheet.is_error, sheet.text
    items = [item["item"] for item in sheet.structured["items"]]
    holder, other = sorted(reads, key=lambda read: read.items[0].item != items[0])
    answered = await _call(
        relaying,
        "blind_read_sitting_answer",
        read_ids=ids,
        item=items[0],
        person="Ana@Example.com",
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
        prefer="A",
    )
    again = await _call(relaying, "blind_read_sitting", read_ids=list(reversed(ids)), rater=PERSON)

    assert all(_unblinding(read, sheet.structured) == [] for read in reads)
    assert len(items) == sum(len(read.items) for read in reads)
    assert not answered.is_error, answered.text
    assert answered.structured == {
        "read_ids": sorted(ids),
        "person": PERSON,
        "answered": 1,
        "items": len(items),
        "next": items[1],
    }, "the person's progress, and nothing that names the read holding the item"
    stored, _ = _stored(host, holder.id)
    assert [(answer.item, answer.rater, answer.collected_by) for answer in stored.answers] == [
        (items[0], PERSON, CALLER.identity)
    ]
    assert _stored(host, other.id)[0].answers == []
    assert again.structured["answered"] == [items[0]] and again.structured["next"] == items[1]
    assert again.structured["name"] == sheet.structured["name"], "the same reads in any order sit alike"


async def test_a_sitting_answer_is_refused_as_a_read_s_own_would_be_and_under_its_own_operation() -> None:
    host, fixture, _ = _world()
    reads = await _sat(host, fixture)
    ids = [read.id for read in reads]
    item = reads[0].items[0].item
    relaying = _with(host, attests_person=_sitting_attests)
    verdicts = {f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"}
    answer: dict[str, Any] = {"item": item, "person": PERSON, "verdicts": verdicts}

    # The world's host vouches for a read's own answer and not for a sitting's: a host opts in per operation.
    unvouched = await _call(host, "blind_read_sitting_answer", read_ids=ids, **answer)
    off_scale = await _call(
        relaying, "blind_read_sitting_answer", read_ids=ids, **{**answer, "verdicts": {f"A/{DIM.name}": "9"}}
    )
    unheld = await _call(relaying, "blind_read_sitting_answer", read_ids=ids, **{**answer, "item": "0123456789ab"})
    alone = await _call(relaying, "blind_read_sitting", read_ids=ids[:1])
    twice = await _call(relaying, "blind_read_sitting", read_ids=[ids[0], ids[0]])

    assert unvouched.refusal is not None and unvouched.refusal.status == 403, unvouched.text
    assert off_scale.is_error and "does not hold" in off_scale.text, off_scale.text
    assert unheld.is_error and "no read of the sitting holds" in unheld.text, unheld.text
    assert alone.is_error and twice.is_error and "named twice" in twice.text, (alone.text, twice.text)
    assert all(_stored(host, read.id)[0].answers == [] for read in reads), "no refused answer was written"


async def test_pair_reads_that_show_one_case_are_never_sat_together() -> None:
    host, fixture, _ = _world()
    first, second = await _pair_read(host, fixture), await _pair_read(host, fixture)

    sat = await _call(host, "blind_read_sitting", read_ids=[first["read_id"], second["read_id"]])

    assert sat.is_error and "control output" in sat.text and "blind_read_sitting_create" in sat.text, sat.text


async def test_a_closed_read_leaves_the_sitting_s_sheet_and_the_others_go_on() -> None:
    host, fixture, _ = _world()
    closing, going_on = await _sat(host, fixture)
    ids = [closing.id, going_on.id]
    relaying = _with(host, attests_person=_sitting_attests)
    verdicts = {f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"}

    closed = await _call(relaying, "blind_read_close", read_id=closing.id)
    sheet = await _call(relaying, "blind_read_sitting", read_ids=ids, rater=PERSON)
    refused = await _call(
        relaying,
        "blind_read_sitting_answer",
        read_ids=ids,
        item=closing.items[0].item,
        person=PERSON,
        verdicts=verdicts,
    )
    kept = await _call(
        relaying,
        "blind_read_sitting_answer",
        read_ids=ids,
        item=going_on.items[0].item,
        person=PERSON,
        verdicts=verdicts,
    )

    assert not closed.is_error, closed.text
    assert [item["item"] for item in sheet.structured["items"]] == [item.item for item in going_on.items]
    assert refused.is_error and "was closed" in refused.text, refused.text
    assert not kept.is_error, kept.text
    assert [answer.item for answer in _stored(host, going_on.id)[0].answers] == [going_on.items[0].item]


# --- who may answer --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("check", ["none", "declines"])
async def test_an_unattested_person_s_answer_is_refused_and_nothing_is_written(check: str) -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None
    refusing = _with(host, attests_person=None if check == "none" else (lambda **_: None))

    outcome = await _call(
        refusing,
        "blind_read_answer",
        read_id=read.id,
        item=read.items[0].item,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
        prefer="A",
    )

    assert outcome.is_error and outcome.refusal is not None
    assert (outcome.refusal.kind, outcome.refusal.status) == ("refused", 403)
    after = off_loop(host.eval_host.storage.load_blind_read_with_etag, read.id, TOYHOST_SCOPE)[0]
    assert after is not None and after.answers == []


async def test_an_attested_answer_is_the_host_s_name_for_the_person_and_an_answer_the_item_does_not_ask_is_refused() -> (
    None
):
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None
    item = read.items[0].item

    off_scale = await _call(
        host, "blind_read_answer", read_id=read.id, item=item, person="Ana@Example.com", verdicts={f"A/{DIM.name}": "9"}
    )
    kept = await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=item,
        person="Ana@Example.com",
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
        prefer="B",
        answer_reason="B keeps the totals block",
    )
    as_model = await _call(
        host, "blind_read_answer", read_id=read.id, item=item, person=PERSON, made_by="model", skip=True
    )

    assert off_scale.is_error and "scale" in off_scale.text
    assert not kept.is_error, kept.text
    assert as_model.is_error, "no action takes a model's answer"
    stored = off_loop(host.eval_host.storage.load_blind_read_with_etag, read.id, TOYHOST_SCOPE)[0]
    assert stored is not None
    (answer,) = stored.answers
    assert (answer.rater, answer.made_by, answer.collected_by, answer.prefer) == (
        PERSON,
        "person",
        CALLER.identity,
        "B",
    )


# --- a model's answers ------------------------------------------------------------------------------------------


def _reply() -> str:
    return json.dumps({"verdicts": {"A": {DIM.name: "4"}}, "prefer": "none", "reason": "keeps the layout"})


async def test_a_model_s_answers_are_kept_only_from_inside_the_read_s_own_review_job() -> None:
    host, fixture, built = _world(reviewer_reply=_reply())
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    assert not created.is_error, created.text
    read_id = created.structured["read_id"]
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)[0]
    assert read is not None
    forged = [
        BlindAnswer(
            item=read.items[0].item,
            rater=REVIEWER,
            made_by="model",
            verdicts=[BlindVerdict(slot="A", dim=DIM.name, score=5)],
        )
    ]
    review = BlindReview(reviewer=REVIEWER, asked=1)

    _, etag = _stored(host, read_id)

    with pytest.raises(EvalServiceError) as outside:
        off_loop(keep_review, host.eval_host, read_id, TOYHOST_SCOPE, forged, review)
    with job_running("someone-else"), pytest.raises(EvalServiceError) as other_job:
        # A thread carrying the job's context, as the job's own store calls run off the loop.
        await asyncio.to_thread(keep_review, host.eval_host, read_id, TOYHOST_SCOPE, forged, review)
    refused, refused_etag = _stored(host, read_id)

    assert (refused, refused_etag) == (read, etag), "nothing was written: the read is as drawn, its etag unmoved"
    assert (refused.answers, refused.reviews, _ratings(host, refused)) == ([], [], [])
    started = await _call(host, "blind_read_review", read_id=read_id)
    assert not started.is_error, started.text
    (handle,) = started.structured["jobs"]
    status = await settled(host, handle["job_id"])

    assert outside.value.status_code == 403 and other_job.value.status_code == 403
    assert status.status == "completed", status
    assert status.result is not None and status.result["read_id"] == read_id, "the job hands back the read's line"
    stored = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)[0]
    assert stored is not None and stored.review_job_id is not None
    assert {(answer.rater, answer.made_by) for answer in stored.answers} == {(REVIEWER, "model")}
    assert len(stored.answers) == len(stored.items), "every item answered, by the declared reviewer"
    assert [client.calls for client in built if client.calls], "the job made the calls"
    line = off_loop(blind_read_get, host.eval_host, read_id, TOYHOST_SCOPE)
    assert [(rater.rater, rater.made_by) for rater in line.raters] == [(REVIEWER, "model")]

    # Inside the read's own job, an answer naming any model but the declared reviewer is refused, and nothing written.
    reviewed, reviewed_etag = _stored(host, read_id)
    assert reviewed.review_job_id is not None
    stray = [forged[0].model_copy(update={"rater": "reviewer/a-stray-model"})]
    with job_running(reviewed.review_job_id), pytest.raises(EvalServiceError) as from_a_stray:
        await asyncio.to_thread(keep_review, host.eval_host, read_id, TOYHOST_SCOPE, stray, review)
    assert from_a_stray.value.status_code == 403 and "a-stray-model" in str(from_a_stray.value)
    assert _stored(host, read_id) == (reviewed, reviewed_etag)


async def test_a_review_whose_job_fails_to_start_leaves_the_read_free_for_the_next_review(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, fixture, _ = _world(reviewer_reply=_reply())
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    assert not created.is_error, created.text
    read_id = created.structured["read_id"]
    storage = host.eval_host.storage
    save_job_record = storage.save_job_record
    refused: list[str] = []

    def refuse_the_first(document: dict[str, Any], /, *, if_match: str | None, create_only: bool = False) -> None:
        if not refused:
            refused.append(str(document.get("id")))
            raise StorageError("the job table is read-only for maintenance")
        save_job_record(document, if_match=if_match, create_only=create_only)

    monkeypatch.setattr(storage, "save_job_record", refuse_the_first)

    failed = await _call(host, "blind_read_review", read_id=read_id)
    after_failure, _ = _stored(host, read_id)
    started = await _call(host, "blind_read_review", read_id=read_id)

    assert failed.is_error and "read-only for maintenance" in failed.text, "the failed start reaches the caller"
    assert refused and after_failure.review_job_id is None, "the claim on a job that never started is released"
    assert not started.is_error, started.text
    (handle,) = started.structured["jobs"]
    status = await settled(host, handle["job_id"])
    assert status.status == "completed", status
    stored, _ = _stored(host, read_id)
    assert len(stored.answers) == len(stored.items), "the next review read every item"


class _StallingReviewer(FixturedClient):
    """A reviewer that answers its first ``answers`` calls and never answers the next, as a provider that hangs."""

    def __init__(self, answers: int) -> None:
        super().__init__(_reply())
        self.answers = answers
        self.stalled = asyncio.Event()

    async def generate(self, **asked: Any) -> Any:
        if len(self.calls) >= self.answers:
            self.stalled.set()
            await asyncio.Event().wait()
        return await super().generate(**asked)


async def test_a_cancelled_review_keeps_every_answer_it_paid_for_and_the_next_review_asks_only_the_rest() -> None:
    host, fixture, _ = _world(reviewer_reply=_reply())
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    assert not created.is_error, created.text
    read_id = created.structured["read_id"]
    stalling, patient = _StallingReviewer(2), FixturedClient(_reply())
    clients = iter((stalling, patient))
    host = _with(host, clients=lambda role, model, *, temperature=None: next(clients))

    started = await _call(host, "blind_read_review", read_id=read_id)
    assert not started.is_error, started.text
    (handle,) = started.structured["jobs"]
    async with asyncio.timeout(10):
        await stalling.stalled.wait()
    await job_cancel(host, handle["job_id"], TOYHOST_SCOPE)
    assert (await settled(host, handle["job_id"])).status == "cancelled"
    cut, _ = _stored(host, read_id)
    resumed = await _call(host, "blind_read_review", read_id=read_id)
    assert not resumed.is_error, resumed.text
    assert (await settled(host, resumed.structured["jobs"][0]["job_id"])).status == "completed"
    done, _ = _stored(host, read_id)

    assert len(cut.items) > 2, "the control: the cancel cut a review with items left to ask"
    assert [(answer.item, answer.rater) for answer in cut.answers] == [(i.item, REVIEWER) for i in cut.items[:2]]
    (stopped,) = cut.reviews
    assert (stopped.reviewer, stopped.calls) == (REVIEWER, 2)
    assert stopped.cost_usd == pytest.approx(0.04), "what the kept answers cost"
    assert stopped.stopped is not None, "a reading cut short never reads as one that asked every item"
    assert len(patient.calls) == len(cut.items) - 2, "no answer already paid for is asked for again"
    assert [answer.item for answer in done.answers] == [item.item for item in done.items]
    first, second = done.reviews
    assert first == stopped, "the next reading stands beside the cut one"
    assert (second.calls, second.reused, second.stopped) == (len(done.items) - 2, 2, None)


async def test_a_read_whose_review_job_s_record_is_gone_takes_the_next_review() -> None:
    """A core reset deletes job records and keeps blind reads, which are durable."""
    host, fixture, _ = _world(reviewer_reply=_reply())
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    read_id = created.structured["read_id"]
    stalling, patient = _StallingReviewer(1), FixturedClient(_reply())
    clients = iter((stalling, patient))
    host = _with(host, clients=lambda role, model, *, temperature=None: next(clients))
    started = await _call(host, "blind_read_review", read_id=read_id)
    (handle,) = started.structured["jobs"]
    async with asyncio.timeout(10):
        await stalling.stalled.wait()
    running = await _call(host, "blind_read_review", read_id=read_id)
    await job_cancel(host, handle["job_id"], TOYHOST_SCOPE)
    await settled(host, handle["job_id"])
    off_loop(host.eval_host.storage.reset_core, [TOYHOST_SCOPE])

    again = await _call(host, "blind_read_review", read_id=read_id)

    assert running.is_error and "is running as job" in running.text, "the control: a review under way is refused"
    assert not again.is_error, again.text
    assert (await settled(host, again.structured["jobs"][0]["job_id"])).status == "completed"
    stored, _ = _stored(host, read_id)
    assert len(stored.answers) == len(stored.items)


async def test_two_reviews_asked_for_at_once_spend_once_and_the_other_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second is asked for while the first's job record is still being written."""
    host, fixture, _ = _world(reviewer_reply=_reply())
    created = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]], reviewer=REVIEWER)
    read_id = created.structured["read_id"]
    clients = [FixturedClient(_reply()), FixturedClient(_reply())]
    unused = iter(clients)
    host = _with(host, clients=lambda role, model, *, temperature=None: next(unused))
    storage = host.eval_host.storage
    save_job_record = storage.save_job_record
    writing, go_on = threading.Event(), threading.Event()
    slow: list[str] = []

    def stall_the_first(document: dict[str, Any], /, *, if_match: str | None, create_only: bool = False) -> None:
        if not slow:
            slow.append(str(document["id"]))
            writing.set()
            assert go_on.wait(10), "the second review never came"
        save_job_record(document, if_match=if_match, create_only=create_only)

    monkeypatch.setattr(storage, "save_job_record", stall_the_first)

    first = asyncio.create_task(_call(host, "blind_read_review", read_id=read_id))
    try:
        assert await asyncio.to_thread(writing.wait, 10)
        second = await _call(host, "blind_read_review", read_id=read_id)
    finally:
        go_on.set()
    asked = [await first, second]

    (started,) = [each for each in asked if not each.is_error]
    (refused,) = [each for each in asked if each.is_error]
    assert "was started by another call" in refused.text or "is running as job" in refused.text
    winner = started.structured["jobs"][0]["job_id"]
    assert (await settled(host, winner)).status == "completed"
    await settled(host, f"action:{slow[0]}")
    stored, _ = _stored(host, read_id)
    assert winner == f"action:{stored.review_job_id}"
    assert len(stored.answers) == len(stored.items)
    assert sum(len(client.calls) for client in clients) == len(stored.items), "each item is paid for once"
    assert [client.closed for client in clients] == [1, 1], "the refused review's client is released too"


async def test_a_read_with_no_declared_reviewer_starts_no_review() -> None:
    host, fixture, built = _world(reviewer_reply=_reply())
    line = await _pair_read(host, fixture)

    outcome = await _call(host, "blind_read_review", read_id=line["read_id"])

    assert outcome.is_error and "declared no reviewer" in outcome.text
    assert not [client for client in built if client.calls]


# --- close -----------------------------------------------------------------------------------------------------


async def test_close_writes_each_answer_as_the_person_s_rating_and_refuses_later_answers() -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None
    first = read.items[0]
    await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
        prefer="A",
    )

    closed = await _call(host, "blind_read_close", read_id=read.id)
    late = await _call(host, "blind_read_answer", read_id=read.id, item=read.items[1].item, person=PERSON, skip=True)
    again = await _call(host, "blind_read_close", read_id=read.id)

    assert not closed.is_error, closed.text
    assert closed.structured["ratings_written"] == 2 and closed.structured["ratings_not_written"] == []
    assert late.is_error and late.refusal is not None and late.refusal.status == 409
    assert again.is_error and again.refusal is not None and again.refusal.status == 409
    ratings = [
        rating
        for output in first.outputs
        for rating in off_loop(
            host.eval_host.storage.query_calibration_ratings, TOYHOST_SCOPE, result_id=output.result_id
        )
    ]
    assert {(r.rater, r.rater_kind, r.source, r.collected_by) for r in ratings} == {
        (PERSON, "person", f"blind_read:{read.id}", CALLER.identity)
    }


#: A key no check a host is served carries (#1208): no kappa, bar verdict, tier or "more results" figure.
UNSERVED = ("kappa", "tier", "results_needed", "lower", "upper", "exact_agreement", "calibration", "decides")


def _served_keys(value: Any) -> set[str]:
    return {key for key in _keys(value) if any(word in key for word in UNSERVED)} | ({"result"} & _keys(value))


async def test_a_1_5_check_is_served_as_its_cross_table_and_agreed_count_with_no_kappa() -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, _ = _stored(host, line["read_id"])
    for item in read.items[:6]:
        answered = await _call(
            host,
            "blind_read_answer",
            read_id=read.id,
            item=item.item,
            person=PERSON,
            verdicts={f"{output.slot}/{DIM.name}": "4" for output in item.outputs},
        )
        assert not answered.is_error, answered.text

    closed = await _call(host, "blind_read_close", read_id=read.id)

    assert not closed.is_error, closed.text
    (check,) = closed.structured["checks"]
    table = check["table"]
    assert (check["scale"], table["scores"]) == ("ordinal", [1, 2, 3, 4, 5])
    assert sum(map(sum, table["counts"])) == check["pairs"] == 12
    assert table["counts"][3] == [sum(column) for column in zip(*table["counts"])], "the person gave every answer a 4"
    assert check["agreed"] == table["counts"][3][3]
    assert (check["catch"], check["false_fail"]) == (None, None)
    assert "a 1-5 criterion has no fixed pass, so no catch rate: the table counts every pair" in check["said"]
    assert "the reader gave every answer one verdict, a 4" in check["said"]
    assert _served_keys(closed.structured) == set(), "no kappa, bar, tier or results-needed figure is served"


async def test_a_pass_fail_check_is_served_as_counts_and_exact_rates_with_a_plain_word_where_a_rate_cannot_exist() -> (
    None
):
    """#1208's cases, as a host is served them from the counts a closed read stores: a judge that passed everything
    while the reader failed two; a reader that failed nothing; and a real disagreement."""
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, etag = _stored(host, line["read_id"])

    def agreement(counts: list[list[int]]) -> BlindAgreement:
        return BlindAgreement(
            dim="answer.grounded",
            scale="pass_fail",
            judge_model=JUDGE_SERVED,
            anchor="person",
            anchor_names=[PERSON],
            pairs=sum(map(sum, counts)),
            results=sum(map(sum, counts)),
            cases=sum(map(sum, counts)),
            blind_pairs=sum(map(sum, counts)),
            random_pairs=sum(map(sum, counts)),
            table=BlindVerdictTable(scores=[0, 1], counts=counts),
        )

    report = BlindReadReport(
        cases=20,
        agreement=[agreement([[0, 2], [0, 18]]), agreement([[0, 0], [3, 17]]), agreement([[6, 2], [3, 9]])],
        reviewer_checks=[
            BlindReviewerCheck(
                dim="answer.grounded",
                reviewer=REVIEWER,
                served_model="reviewer/served-1",
                outputs=20,
                table=BlindVerdictTable(scores=[0, 1], counts=[[1, 1], [0, 18]]),
            )
        ],
    )
    closed = read.model_copy(update={"report": report, "closed_at": "2026-11-16T00:00:00+00:00", "closed_by": "x"})
    off_loop(host.eval_host.storage.save_blind_read, closed, if_match=etag)

    got = await _call(host, "blind_read_get", read_id=read.id)

    assert not got.is_error, got.text
    constant, nothing_failed, disagreeing = got.structured["checks"]
    assert (constant["agreed"], constant["pairs"]) == (18, 20)
    catch = constant["catch"]
    assert (catch["count"], catch["of"]) == (0, 2)
    assert catch["interval"] == [0.0, pytest.approx(0.8419, abs=1e-4)], "exact, not Wilson's 0.66"
    assert catch["said"] == "caught 0 of the 2 the reader failed (exact 95% interval 0 to 84%)"
    assert constant["false_fail"]["said"] == "failed 0 of the 18 the reader passed (exact 95% interval 0 to 19%)"
    assert constant["said"] == ["the judge gave every answer one verdict, pass"]
    assert nothing_failed["catch"] is None
    assert nothing_failed["said"] == [
        "the reader gave every answer one verdict, pass",
        "the reader failed no answer: no catch rate",
    ]
    assert (disagreeing["catch"]["count"], disagreeing["catch"]["of"]) == (6, 8)
    assert (disagreeing["false_fail"]["count"], disagreeing["false_fail"]["of"]) == (3, 12)
    assert disagreeing["said"] == [], "both sides gave both verdicts, and both rates exist"
    (reviewer,) = got.structured["reviewer_checks"]
    assert (reviewer["served_model"], reviewer["agreed"], reviewer["outputs"]) == ("reviewer/served-1", 19, 20)
    assert reviewer["catch"]["said"].startswith("caught 1 of the 2 people failed (exact 95% interval")
    assert _served_keys(got.structured) == set(), "no kappa, bar, tier or results-needed figure is served"


async def test_a_criterion_reworded_since_it_was_judged_is_refused_at_the_draw_and_the_edit_named() -> None:
    """The sheet words a criterion as the scope words it now, and a rating is bound to the wording the judge read. A
    criterion edited after the judging would have the person answer the new question and the answer stored as a label
    of the old one; the draw leaves such a result out, and with none left it refuses, naming the edit."""
    host, fixture, _ = _world()
    edited = DIM.model_copy(update={"description": "The extracted fields keep the invoice's layout and its totals."})
    off_loop(host.eval_host.storage.save_rubric_dim, make_rubric_dim(scope_id=TOYHOST_SCOPE, key=DIM.name, dim=edited))

    outcome = await _call(host, "blind_read_create", run_ids=[fixture.campaign.run_ids[0]])

    assert outcome.is_error, "a read whose every result was judged on other wording has nothing honest to show"
    assert "judged on other wording of a criterion" in outcome.text, outcome.text
    assert off_loop(host.eval_host.storage.query_blind_reads, TOYHOST_SCOPE) == []


async def test_an_answer_landing_as_the_read_closes_refuses_the_close_and_no_rating_exists_for_the_open_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, _ = _stored(host, line["read_id"])
    first, second = read.items[0], read.items[1]
    answered = await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"{output.slot}/{DIM.name}": "4" for output in first.outputs},
    )
    assert not answered.is_error, answered.text
    storage = host.eval_host.storage
    load = storage.load_blind_read_with_etag
    landed: list[str] = []

    def load_then_another_answer_lands(read_id: str, scope_id: str) -> tuple[BlindRead | None, str | None]:
        loaded = load(read_id, scope_id)
        if not landed:
            # Between the close's load and its save, another person's answer is written.
            landed.append(second.item)
            blind_read_answer(
                host.eval_host,
                read_id,
                scope_id,
                collected_by=CALLER.identity,
                person="bo@example.com",
                item=second.item,
                verdicts={f"{output.slot}/{DIM.name}": "3" for output in second.outputs},
            )
        return loaded

    monkeypatch.setattr(storage, "load_blind_read_with_etag", load_then_another_answer_lands)
    refused = await _call(host, "blind_read_close", read_id=read.id)
    monkeypatch.setattr(storage, "load_blind_read_with_etag", load)
    still_open, _ = _stored(host, read.id)

    assert landed, "the answer landed inside the close"
    assert refused.is_error and refused.refusal is not None and refused.refusal.status == 409, refused.text
    assert still_open.closed_at is None and len(still_open.answers) == 2
    assert _ratings(host, still_open) == [], "no rating exists for a read that is still open"

    closed = await _call(host, "blind_read_close", read_id=read.id)

    assert not closed.is_error, closed.text
    assert closed.structured["ratings_written"] == len(first.outputs) + len(second.outputs), "asking again closes it"


async def test_a_close_whose_rating_write_fails_is_completed_by_closing_again(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The recovery path: the read is closed before its ratings are written; a rating write the store refuses reaches
    the caller as a 503 naming the remedy (close it again), the store's failure attached and logged; the next close
    writes what the first did not, then a further close is refused."""
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, _ = _stored(host, line["read_id"])
    first = read.items[0]
    assert len(first.outputs) == 2
    await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
        prefer="A",
    )
    storage = host.eval_host.storage
    save_rating = storage.save_calibration_rating
    writes: list[str] = []

    def the_second_and_third_writes_fail(rating: CalibrationRating) -> None:
        writes.append(rating.id)
        if len(writes) in (2, 3):
            raise StorageError("the ratings table is read-only for maintenance")
        save_rating(rating)

    monkeypatch.setattr(storage, "save_calibration_rating", the_second_and_third_writes_fail)
    failed = await _call(host, "blind_read_close", read_id=read.id)
    after_failure, _ = _stored(host, read.id)
    partly = _ratings(host, after_failure)
    with pytest.raises(StorageError) as again_refused:
        off_loop(blind_read_close, host.eval_host, read.id, TOYHOST_SCOPE, closed_by=CALLER.identity)
    completed = await _call(host, "blind_read_close", read_id=read.id)
    again = await _call(host, "blind_read_close", read_id=read.id)

    assert failed.is_error and failed.refusal is not None
    assert (failed.refusal.kind, failed.refusal.status) == ("storage_failed", 503)
    assert "read-only for maintenance" in failed.text, "the store's own reason"
    assert "close the read again (blind_read_close)" in failed.text, "the refusal names the call that finishes it"
    assert after_failure.closed_at is not None and len(partly) == 1, "closed, with one of its two ratings written"
    cause = again_refused.value.__cause__
    assert isinstance(cause, StorageError) and "read-only for maintenance" in cause.message, "the cause is attached"
    assert [r for r in caplog.records if "ratings_unwritten" in r.getMessage() and r.exc_info], "and recorded"
    assert not completed.is_error, completed.text
    assert (completed.structured["ratings_written"], completed.structured["ratings_not_written"]) == (1, [])
    assert completed.structured["closed_at"] == after_failure.closed_at, "the read was closed once"
    assert again.is_error and again.refusal is not None and again.refusal.status == 409, "nothing is left to write"
    ratings = _ratings(host, after_failure)
    assert sorted((r.rater, r.rater_kind, r.source, r.score) for r in ratings) == [
        (PERSON, "person", f"blind_read:{read.id}", 2),
        (PERSON, "person", f"blind_read:{read.id}", 4),
    ]


async def test_a_closed_read_whose_missing_ratings_are_all_refused_says_why_and_not_to_draw_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, _ = _stored(host, line["read_id"])
    first = read.items[0]
    await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"{output.slot}/{DIM.name}": "4" for output in first.outputs},
    )
    storage = host.eval_host.storage
    save_rating = storage.save_calibration_rating
    lost: list[str] = []

    def the_first_write_fails(rating: CalibrationRating) -> None:
        if not lost:
            lost.append(rating.result_id)
            raise StorageError("the ratings table is read-only for maintenance")
        save_rating(rating)

    monkeypatch.setattr(storage, "save_calibration_rating", the_first_write_fails)
    failed = await _call(host, "blind_read_close", read_id=read.id)
    assert failed.is_error and failed.refusal is not None and failed.refusal.status == 503
    assert _ratings(host, read) == [], "the first refusal stopped the close before any rating was written"
    # The results the unwritten ratings are of are deleted before the read is closed again.
    gone = [output.result_id for output in first.outputs]
    assert all(off_loop(storage.delete_eval_result, result_id, TOYHOST_SCOPE) for result_id in gone)

    refused = await _call(host, "blind_read_close", read_id=read.id)

    assert refused.is_error and refused.refusal is not None and refused.refusal.status == 409, refused.text
    assert "draw another read" not in refused.text, "the read is not the problem: each rating is"
    assert "nothing is left to close" in refused.text
    assert all(result_id in refused.text for result_id in gone), "each refused rating, with why"


async def test_a_closed_read_says_how_many_of_its_ratings_are_stored_and_names_the_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read, _ = _stored(host, line["read_id"])
    first = read.items[0]
    await _call(
        host,
        "blind_read_answer",
        read_id=read.id,
        item=first.item,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "4", f"B/{DIM.name}": "2"},
    )
    storage = host.eval_host.storage
    save_rating = storage.save_calibration_rating
    lost: list[str] = []

    def the_second_write_fails(rating: CalibrationRating) -> None:
        if len(lost) == 1:
            raise StorageError("the ratings table is read-only for maintenance")
        lost.append(rating.result_id)
        save_rating(rating)

    still_open = (await _call(host, "blind_read_get", read_id=read.id)).structured
    monkeypatch.setattr(storage, "save_calibration_rating", the_second_write_fails)
    assert (await _call(host, "blind_read_close", read_id=read.id)).is_error, "the control: the close lost a rating"
    monkeypatch.setattr(storage, "save_calibration_rating", save_rating)

    partly = (await _call(host, "blind_read_get", read_id=read.id)).structured
    listed = (await _call(host, "blind_reads_list")).structured["reads"]
    await _call(host, "blind_read_close", read_id=read.id)
    whole = (await _call(host, "blind_read_get", read_id=read.id)).structured

    (missing,) = {output.result_id for output in first.outputs} - set(lost)
    assert (still_open["ratings_stored"], still_open["ratings_missing"]) == (None, []), "an open read has none"
    assert partly["ratings_stored"] == 1
    assert partly["ratings_missing"] == [f"{PERSON} on {DIM.name} of result {missing}"]
    own = next(each for each in listed if each["read_id"] == read.id)
    assert (own["ratings_stored"], own["ratings_missing"]) == (None, []), "a listing reads no rating, and claims none"
    assert (whole["ratings_stored"], whole["ratings_missing"]) == (2, [])


async def _reviewed_and_closed(host: OpsHost, run_id: str, served: str) -> BlindRead:
    """A read of one run's outputs, answered by its reviewer as ``served`` serves it, and closed."""
    client = FixturedClient(_reply())
    client.completion.served_model = served
    host = _with(host, clients=lambda role, model, *, temperature=None: client)
    created = await _call(host, "blind_read_create", run_ids=[run_id], reviewer=REVIEWER)
    read_id = created.structured["read_id"]
    started = await _call(host, "blind_read_review", read_id=read_id)
    assert (await settled(host, started.structured["jobs"][0]["job_id"])).status == "completed"
    closed = await _call(host, "blind_read_close", read_id=read_id)
    assert not closed.is_error, closed.text
    return _stored(host, read_id)[0]


async def test_each_read_s_model_ratings_stand_and_name_their_read_and_the_model_that_served_them() -> None:
    """One reviewer id asked in three reads of the same outputs, a second model serving it from the second on."""
    host, fixture, _ = _world()
    run_id = fixture.campaign.run_ids[0]

    served_by = ("vendor/a-1", "vendor/b-2", "vendor/b-2")
    reads = [await _reviewed_and_closed(host, run_id, served) for served in served_by]

    # A draw takes one of a case's repeats, so two reads share the results both drew.
    drew = [{output.result_id for item in read.items for output in item.outputs} for read in reads]
    assert drew[0] & drew[1] and drew[1] & drew[2], "the control: reads that rate one result, by two models and by one"
    stored = {rating.id: rating for read in reads for rating in _ratings(host, read)}.values()
    assert {(r.rater, r.rater_kind, r.collected_by, r.labelled_by) for r in stored} == {
        (REVIEWER, "agent", None, "agent")
    }
    assert sorted((r.result_id, r.source, r.served_model) for r in stored) == sorted(
        (result_id, f"blind_read:{read.id}", served)
        for read, results, served in zip(reads, drew, served_by, strict=True)
        for result_id in results
    )
    got = [(await _call(host, "blind_read_get", read_id=read.id)).structured for read in reads]
    assert [(line["ratings_stored"], line["ratings_missing"]) for line in got] == [(len(each), []) for each in drew]


async def test_a_read_closed_before_a_model_s_rating_named_its_read_has_nothing_left_to_write() -> None:
    store = InMemoryDocumentStore()
    host, fixture, _ = _world(store=store)
    read = await _reviewed_and_closed(host, fixture.campaign.run_ids[0], "vendor/a-1")
    storage = host.eval_host.storage
    named = _ratings(host, read)
    for rating in named:
        document = rating.to_dict()
        for field in ("id", "source", "served_model"):
            del document[field]
        assert off_loop(store.delete, rating.id, TOYHOST_SCOPE)
        off_loop(storage.save_calibration_rating, CalibrationRating.model_validate(document))
    before = _ratings(host, read)
    assert {(r.source, r.served_model) for r in before} == {(None, None)} and len(before) == len(named), "the control"

    got = await _call(host, "blind_read_get", read_id=read.id)
    again = await _call(host, "blind_read_close", read_id=read.id)

    assert (got.structured["ratings_stored"], got.structured["ratings_missing"]) == (len(named), [])
    assert again.is_error and again.refusal is not None and again.refusal.status == 409
    assert _ratings(host, read) == before, "the older ratings stand as they were stored"


async def test_an_early_close_reads_the_preference_by_the_anytime_test() -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture, planned_items=12)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None
    candidate = next(arm.key for arm in read.arms if arm.role == "candidate")
    pairs = [item for item in read.items[: read.draw.planned_items] if len(item.outputs) == 2]
    assert len(pairs) >= 9, "the toy corpus holds enough pairs for a read"
    for item in pairs[:9]:
        slot = next(output.slot for output in item.outputs if output.arm == candidate)
        outcome = await _call(host, "blind_read_answer", read_id=read.id, item=item.item, person=PERSON, prefer=slot)
        assert not outcome.is_error, outcome.text
    still_open = await _call(host, "blind_read_get", read_id=read.id)

    closed = await _call(host, "blind_read_close", read_id=read.id)

    assert still_open.structured["preferences"] == [], "withheld while open"
    assert not closed.is_error, closed.text
    assert closed.structured["closed_early"] is True
    (preference,) = closed.structured["preferences"]
    assert (preference["made_by"], preference["test"], preference["prefer_candidate"]) == ("person", "anytime", 9)
    assert preference["verdict"] in ("improved", "not_separated") and preference["p"] is not None
    # Stored as its counts (#1236): the door reads its p and verdict off them when it loads the read, as the close did.
    stored, _ = _stored(host, read.id)
    assert stored.report is not None
    (kept,) = stored.report.preferences
    assert (kept.p, kept.verdict, kept.stake_items) == (None, None, len(pairs))
    assert not {"p", "verdict"} & set(kept.to_dict()), "the stored preference carries no p or verdict"
    loaded = await _call(host, "blind_read_get", read_id=read.id)
    assert not loaded.is_error, loaded.text
    (served,) = loaded.structured["preferences"]
    assert (served["p"], served["verdict"]) == (preference["p"], preference["verdict"])


async def test_a_reviewer_s_preference_is_served_once_per_served_model_with_the_model_named() -> None:
    """One reviewer id whose answers two served models gave, the two disagreeing: the door serves two preferences,
    each naming its served model, and never one pooled over both."""
    host, fixture, _ = _world(reviewer_reply=_reply())
    line = await _pair_read(host, fixture, reviewer=REVIEWER)
    read_id = line["read_id"]
    started = await _call(host, "blind_read_review", read_id=read_id)
    assert not started.is_error, started.text
    (handle,) = started.structured["jobs"]
    assert (await settled(host, handle["job_id"])).status == "completed"
    read, _ = _stored(host, read_id)
    assert read.review_job_id is not None
    candidate = next(arm.key for arm in read.arms if arm.role == "candidate")
    pairs = [item.item for item in read.items[: read.draw.planned_items] if len(item.outputs) == 2]
    assert len(pairs) >= 4, "the toy corpus holds enough pairs for a read"
    first = set(pairs[: len(pairs) // 2])

    def answer(position: int) -> BlindAnswer:
        """Every item answered again: the first half of the pairs preferring the candidate under one served model,
        the rest preferring the control under another."""
        item = read.items[position]
        served = "reviewer/a-1" if item.item in first or len(item.outputs) == 1 else "reviewer/b-2"
        prefer = None
        if len(item.outputs) == 2:
            to_candidate = item.item in first
            prefer = next(output.slot for output in item.outputs if (output.arm == candidate) == to_candidate)
        return BlindAnswer(
            item=item.item,
            rater=REVIEWER,
            made_by="model",
            reviewer_served_model=served,
            verdicts=[BlindVerdict(slot=output.slot, dim=DIM.name, score=4) for output in item.outputs],
            prefer=prefer,
        )

    answers = [answer(position) for position in range(len(read.items))]
    with job_running(read.review_job_id):
        await asyncio.to_thread(
            keep_review, host.eval_host, read_id, TOYHOST_SCOPE, answers, BlindReview(reviewer=REVIEWER, asked=1)
        )

    closed = await _call(host, "blind_read_close", read_id=read_id)

    assert not closed.is_error, closed.text
    served = sorted(
        (p["raters"], p["prefer_candidate"], p["prefer_control"])
        for p in closed.structured["preferences"]
        if p["made_by"] == "model"
    )
    half = len(first)
    assert served == [([REVIEWER], 0, len(pairs) - half), ([REVIEWER], half, 0)], "two preferences, never one pooled"
    named = {
        p["served_model"]: (p["prefer_candidate"], p["prefer_control"])
        for p in closed.structured["preferences"]
        if p["made_by"] == "model"
    }
    assert named == {"reviewer/a-1": (half, 0), "reviewer/b-2": (0, len(pairs) - half)}


# --- the sheet conformance check -------------------------------------------------------------------------------


def test_the_quick_path_s_page_keeps_the_sheet_s_order_next_and_slots() -> None:
    check_sheet_renderer(blind_read_html)


@pytest.mark.parametrize(
    ("render", "rule"),
    [
        (lambda sheet: "\n".join(sorted(item.case_material for item in sheet.items)), "in order"),
        (lambda sheet: "\n".join(item.case_material for item in sheet.items[2:]), "next first"),
        (
            lambda sheet: "\n".join(
                f"{item.case_material}\n" + "\n".join(sorted(output.text for output in item.outputs))
                for item in sheet.items
            ),
            "slots as given",
        ),
    ],
    ids=["re-sorted items", "opens past next", "re-sorted slots"],
)
def test_a_renderer_that_re_sorts_or_skips_ahead_is_refused_by_the_rule_it_breaks(render: Any, rule: str) -> None:
    with pytest.raises(SheetConformanceFailure, match=rule):
        check_sheet_renderer(render)


def test_a_renderer_that_shows_from_next_on_keeps_the_sheet() -> None:
    check_sheet_renderer(
        lambda sheet: "\n".join(
            f"{item.case_material}\n" + "\n".join(f"{output.slot}: {output.text}" for output in item.outputs)
            for item in sheet.items
            if item.item not in sheet.answered
        )
    )


# --- the courier example: a host's side of the door ------------------------------------------------------------


def test_the_courier_s_sheet_page_keeps_the_sheet() -> None:
    """The courier renders the sheet as its page receives it: the blind_read_sheet action's JSON."""
    check_sheet_renderer(lambda sheet: courier_sheet_page(sheet.model_dump(mode="json")))


async def test_the_courier_vouches_for_its_dispatch_desk_alone() -> None:
    host, fixture, _ = _world()
    line = await _pair_read(host, fixture)
    read = off_loop(host.eval_host.storage.load_blind_read_with_etag, line["read_id"], TOYHOST_SCOPE)[0]
    assert read is not None

    answer: Literal["blind_read_answer"] = "blind_read_answer"
    assert (
        courier_attests(scope_id=COURIER_SCOPE, caller=COURIER_DISPATCH_DESK, person=" Dana ", operation=answer)
        == "dana"
    )
    assert courier_attests(scope_id=COURIER_SCOPE, caller="agent:someone", person="dana", operation=answer) is None
    assert (
        courier_attests(scope_id=TOYHOST_SCOPE, caller=COURIER_DISPATCH_DESK, person="dana", operation=answer) is None
    )
    assert (
        courier_attests(
            scope_id=COURIER_SCOPE, caller=COURIER_DISPATCH_DESK, person="dana", operation="label_queue_rate"
        )
        is None
    ), "an operation the desk does not relay"
    refused = await _call(
        _with(host, attests_person=courier_attests),
        "blind_read_answer",
        read_id=read.id,
        item=read.items[0].item,
        person="dana",
        skip=True,
    )
    assert refused.is_error and refused.refusal is not None and refused.refusal.status == 403, "not its scope or desk"
