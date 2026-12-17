"""The label queue: the items a person should label next, ranked by judge disagreement, and the person's label of one.

Pinned here, each as the refusal or the order it is and not only as a happy path:

- judged outputs are ranked by the mean kappa cost of their pairs of judge readings, most first: a "can't tell" (cost
  1) before a 2 against a 5 (9/16) before a 3 against a 4 (1/16), and an output read once after every one read twice;
- an item a person has labelled leaves the queue and is counted by who labelled it; an agent's own rating does not
  take it out;
- an item carries nothing that unblinds: no judge score, no arm, run, result or case id, no fingerprint, no served
  model, on a judged queue and on a blind read's;
- a person's label is recorded only when the host attests the caller relaying it: with no check, or a check that
  declines, it is refused (403) before the handle is even resolved, and nothing is written;
- a model's draft the person confirmed is its own kind of label: stored as an agent's rating under the person's name,
  read as ``confirmed_draft``, never paired with the judge as a person's label nor counted among people's scores, and
  an agent's own rating under that name does not replace it;
- a blind read's pair item round-trips: it is served as two slotted outputs asking a preference, the person's answer
  lands on the read as theirs, and the item leaves the queue; a blind read takes no confirmed draft;
- both actions mount with their classes, and their results' fields carry no word kept internal.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, cast

from threetears.evals.actions import Caller, MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis import judge_agreement
from threetears.evals.analysis.agreement import person_scores_by_result
from threetears.evals.analysis.blind_read import read_sample
from threetears.evals.analysis.label_queue import label_handle
from threetears.evals.ops import result_rate
from threetears.evals.ops.analysis import CampaignChanges, campaign_update
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.label_queue import LabelQueue, LabelRecorded
from threetears.evals.schema import (
    CalibrationRating,
    EvalResult,
    JudgedArtifact,
    JudgeEvidence,
    RubricDim,
    label_key_of,
)
from threetears.evals.schema.models import SecondJudge, SecondJudgeScore, SecondJudging
from packages.evals.tests.factories import make_eval_trace, make_rubric_dim
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_JUDGED_DIMENSION
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, OpsFixture, ops_fixture

PERSON = "ana@example.com"
JUDGE_SERVED = "judge/served-toy"
SECOND_JUDGE = "judge/second-toy"
DRAFTER = "drafter/model-x"
DIM = RubricDim(
    name=TOYHOST_JUDGED_DIMENSION,
    description="The extracted fields keep the invoice's layout.",
    scale="ordinal",
    scoring_guide={"5": "every field where the invoice has it"},
)

#: Words a response field never carries: kept for internal names, or ruled to mean something else.
INTERNAL_WORDS = ("anchor", "standing", "tier", "ordinal_", "null")


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """The host's check: it vouches for :data:`CALLER` relaying anyone through ``label_queue_rate``."""
    return person.lower() if (caller, operation) == (CALLER.identity, "label_queue_rate") else None


def _with(host: OpsHost, **changes: Any) -> OpsHost:
    launch = host.launch
    return replace(host, launch=replace(launch, eval_host=replace(launch.eval_host, **changes)))


def _results(host: OpsHost, fixture: OpsFixture) -> list[EvalResult]:
    storage = host.eval_host.storage
    return [
        result
        for run_id in fixture.campaign.run_ids
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
    ]


def _world() -> tuple[OpsHost, OpsFixture]:
    """The toy corpus campaign, its results judged with label keys and stored evidence (each its own output), its
    criterion catalogued, its first arm the control; a host attesting :data:`CALLER` for anyone."""
    fixture = off_loop(ops_fixture)
    eval_host = fixture.host.eval_host
    storage = eval_host.storage
    off_loop(storage.save_rubric_dim, make_rubric_dim(scope_id=TOYHOST_SCOPE, key=DIM.name, dim=DIM))
    cases: dict[str, int] = {}
    arms: dict[str, int] = {}
    for run_id in fixture.campaign.run_ids:
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            case = cases.setdefault(result.test_case_id, len(cases) + 1)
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
    return _with(fixture.host, attests_person=_attests), fixture


def _second(host: OpsHost, result: EvalResult, first: int, second: int | None) -> None:
    """Give ``result`` a second judge's answer on the criterion: ``second``, or "can't tell" for None; its first score
    set to ``first``."""
    judged = result.judge_score(DIM.name)
    assert judged is not None
    own = judged.model_copy(update={"score": first})
    answered = SecondJudgeScore(
        dim=DIM.name,
        scale="ordinal",
        first_score=first,
        first_served_model=JUDGE_SERVED,
        first_judge_config_id=None,
        first_judge_temperature=None,
        first_judge_sent_settings=None,
        **(
            {"second": own.model_copy(update={"score": second, "served_model": SECOND_JUDGE})}
            if second is not None
            else {"cannot_tell": "the layout cannot be read from this"}
        ),
    )
    judging = SecondJudging(
        pass_id="second-pass",
        judge=SecondJudge(model=SECOND_JUDGE),
        sample_fraction=1.0,
        sample_seed=0,
        scores=[answered],
    )
    updated = result.model_copy(
        update={
            "rubric_scores": [own if score.dim == DIM.name else score for score in result.rubric_scores],
            "judge_seconds": [judging],
        }
    )
    off_loop(host.eval_host.storage.replace_eval_result, updated, if_match=None)


def _evals() -> MountedTool:
    return {tool.name: tool for tool in eval_catalogue().mount_all(standard_tools())}["evals"]


async def _call(host: OpsHost, action: str, caller: Caller = CALLER, **params: Any) -> Any:
    return await _evals().call({"action": action, **params}, host=host, caller=caller)


async def _queue(host: OpsHost, **source: Any) -> dict[str, Any]:
    outcome = await _call(host, "label_queue_list", **source)
    assert not outcome.is_error, outcome.text
    assert outcome.structured is not None
    return dict(outcome.structured)


def _handle(result: EvalResult) -> str:
    return label_handle(TOYHOST_SCOPE, result.id, DIM.name)


def _ratings(host: OpsHost) -> list[CalibrationRating]:
    return off_loop(host.eval_host.storage.query_calibration_ratings, TOYHOST_SCOPE)


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _schema_fields(model: type[Any]) -> set[str]:
    schema = model.model_json_schema()
    shapes = [schema, *schema.get("$defs", {}).values()]
    return {name for shape in shapes for name in shape.get("properties", {})}


def _unblinding(host: OpsHost, fixture: OpsFixture, served: dict[str, Any]) -> list[str]:
    """What in a served queue page (its JSON, read at every depth) would pair an output with its arm or its score."""
    text = json.dumps(served["items"])
    results = _results(host, fixture)
    forbidden = {
        *(result.id for result in results),
        *(result.eval_run_id for result in results),
        *(result.variant_key for result in results),
        *(result.test_case_id for result in results),
        *(score.output_fingerprint or "" for result in results for score in result.rubric_scores),
        *(score.criterion_fingerprint or "" for result in results for score in result.rubric_scores),
        JUDGE_SERVED,
        SECOND_JUDGE,
    } - {""}
    leaked = [value for value in forbidden if value in text]
    keys = _keys(served["items"])
    leaked += sorted(key for key in keys if "fingerprint" in key or key.endswith("_id"))
    leaked += sorted({"score", "scores", "disagreement", "arm", "arms", "rater", "model", "judge"} & keys)
    return leaked


# --- the order -----------------------------------------------------------------------------------------------------


async def test_judged_outputs_are_ranked_by_the_kappa_cost_of_their_judge_readings_most_first() -> None:
    host, fixture = _world()
    results = sorted(_results(host, fixture), key=lambda result: result.id)
    cannot, far, near = results[0], results[1], results[2]
    _second(host, far, 2, 5)
    _second(host, near, 3, 4)
    _second(host, cannot, 3, None)

    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=200)

    handles = [item["handle"] for item in queue["items"]]
    assert handles[:3] == [_handle(cannot), _handle(far), _handle(near)]
    assert queue["order"] == "judge_disagreement" and queue["source"] == "judged"
    assert queue["measured"] == 3, "only the three outputs a second judge read carry a pair"
    assert queue["total"] == len(results) == len(handles), "an output read once is queued after, not left out"
    assert queue["labelled"] == {} and queue["excluded"] == {}


async def test_the_queue_pages_by_offset_and_says_how_much_follows() -> None:
    host, fixture = _world()
    whole = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    first = await _queue(host, campaign_id=fixture.campaign.id, limit=5)
    second = await _queue(host, campaign_id=fixture.campaign.id, limit=5, offset=first["next_offset"])

    assert [item["handle"] for item in first["items"] + second["items"]] == [
        item["handle"] for item in whole["items"][:10]
    ]
    assert (first["offset"], first["next_offset"], first["total"]) == (0, 5, whole["total"])


# --- labelled items leave ------------------------------------------------------------------------------------------


async def test_an_item_a_person_labelled_leaves_the_queue_and_an_agent_s_rating_does_not_take_it_out() -> None:
    host, fixture = _world()
    results = sorted(_results(host, fixture), key=lambda result: result.id)
    _second(host, results[0], 1, 5)
    _second(host, results[1], 2, 5)
    before = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    top = before["items"][0]["handle"]
    assert top == _handle(results[0])

    off_loop(
        result_rate,
        host.eval_host,
        results[1].id,
        TOYHOST_SCOPE,
        rubric_dim=DIM.name,
        score=3,
        reason="an agent's own view",
        rater="agent-x",
    )
    rated = await _call(
        host,
        "label_queue_rate",
        campaign_id=fixture.campaign.id,
        handle=top,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "2"},
        answer_reason="two fields out of place",
    )
    assert not rated.is_error, rated.text
    after = await _queue(host, campaign_id=fixture.campaign.id, limit=200)

    handles = [item["handle"] for item in after["items"]]
    assert top not in handles and _handle(results[1]) == handles[0], "the agent's rating left its item queued"
    assert after["labelled"] == {"person": 1}
    assert after["total"] == before["total"] - 1
    (mine,) = [rating for rating in _ratings(host) if rating.rater_kind == "person"]
    assert (mine.result_id, mine.rater, mine.score, mine.labelled_by) == (results[0].id, PERSON, 2, "person")
    assert (mine.source, mine.collected_by) == (f"label_queue:{fixture.campaign.id}", CALLER.identity)
    assert rated.structured == {
        "handle": top,
        "labelled_by": "person",
        "recorded": "rating",
        "rater": PERSON,
        "replaced": False,
    }


async def test_an_answer_the_item_does_not_ask_is_refused_and_nothing_is_written() -> None:
    host, fixture = _world()
    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=1)
    handle = queue["items"][0]["handle"]
    for wrong in ({"verdicts": {f"B/{DIM.name}": "3"}}, {"verdicts": {f"A/{DIM.name}": "7"}}, {"prefer": "A"}):
        outcome = await _call(
            host, "label_queue_rate", campaign_id=fixture.campaign.id, handle=handle, person=PERSON, **wrong
        )
        assert outcome.is_error and outcome.refusal.status == 422, (wrong, outcome.text)
    unknown = await _call(
        host,
        "label_queue_rate",
        campaign_id=fixture.campaign.id,
        handle=f"{'0' * 24}/{DIM.name}",
        person=PERSON,
        verdicts={f"A/{DIM.name}": "3"},
    )
    assert unknown.is_error and unknown.refusal.status == 404, unknown.text
    assert _ratings(host) == []


# --- blind ---------------------------------------------------------------------------------------------------------


async def test_a_judged_item_carries_no_score_arm_or_id_that_would_unblind_a_person() -> None:
    host, fixture = _world()
    results = sorted(_results(host, fixture), key=lambda result: result.id)
    _second(host, results[0], 1, 5)

    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=200)

    assert queue["items"] and all(item["kind"] == "single" for item in queue["items"])
    assert _unblinding(host, fixture, queue) == []
    first = queue["items"][0]
    assert first["outputs"] == [{"slot": "A", "text": first["outputs"][0]["text"]}]
    assert first["ask"] == {"verdicts": [DIM.name], "preference": False}
    assert [criterion["dim"] for criterion in first["criteria"]] == [DIM.name]


async def test_no_response_field_carries_a_word_kept_internal() -> None:
    declared = {field for model in (LabelQueue, LabelRecorded) for field in _schema_fields(model)}
    assert {"labelled_by", "labelled", "handle"} <= declared
    assert not [field for field in declared if any(word in field for word in INTERNAL_WORDS)], sorted(declared)


# --- who labels ----------------------------------------------------------------------------------------------------


async def test_an_unattested_person_s_label_is_refused_before_anything_is_read_and_nothing_is_written() -> None:
    host, fixture = _world()
    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=1)
    handle = queue["items"][0]["handle"]
    stranger = Caller(scope_id=TOYHOST_SCOPE, identity="someone-else")
    for check_host, caller in ((_with(host, attests_person=None), CALLER), (host, stranger)):
        for asked in (handle, f"{'0' * 24}/{DIM.name}"):
            outcome = await _call(
                check_host,
                "label_queue_rate",
                caller,
                campaign_id=fixture.campaign.id,
                handle=asked,
                person=PERSON,
                verdicts={f"A/{DIM.name}": "3"},
            )
            assert outcome.is_error and outcome.refusal.status == 403, outcome.text
    assert _ratings(host) == []


# --- a confirmed draft ---------------------------------------------------------------------------------------------


async def test_a_confirmed_draft_is_kept_apart_and_never_counted_as_a_person_s_label() -> None:
    host, fixture = _world()
    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    handle = queue["items"][0]["handle"]

    rated = await _call(
        host,
        "label_queue_rate",
        campaign_id=fixture.campaign.id,
        handle=handle,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "4"},
        draft_by=DRAFTER,
    )

    assert not rated.is_error, rated.text
    assert rated.structured["labelled_by"] == "confirmed_draft"
    (draft,) = _ratings(host)
    assert (draft.rater, draft.rater_kind, draft.labelled_by) == (PERSON, "agent", "confirmed_draft")
    assert draft.confirmed_draft is not None
    assert (draft.confirmed_draft.drafted_by, draft.confirmed_draft.collected_by) == (DRAFTER, CALLER.identity)
    assert (draft.source, draft.collected_by) == (None, None)
    results = _results(host, fixture)
    agreement = judge_agreement([draft], results)
    assert agreement.dimensions == [] and [entry.reason for entry in agreement.unpaired] == ["rated_by_an_agent"]
    assert person_scores_by_result([draft], results) == {}
    after = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    assert handle not in [item["handle"] for item in after["items"]]
    assert after["labelled"] == {"confirmed_draft": 1}

    # An agent's own rating under the person's name does not replace the person's confirmation.
    overwrite = await _call(
        host,
        "result_rate",
        Caller(scope_id=TOYHOST_SCOPE, identity=PERSON),
        result_id=draft.result_id,
        rubric_dim=DIM.name,
        score=1,
        rating_reason="an agent's own view",
    )
    assert overwrite.is_error and overwrite.refusal.status == 409, overwrite.text
    assert _ratings(host) == [draft]


async def test_the_person_s_own_label_after_a_confirmed_draft_stands_beside_it() -> None:
    host, fixture = _world()
    queue = await _queue(host, campaign_id=fixture.campaign.id, limit=1)
    handle = queue["items"][0]["handle"]
    for extra in ({"draft_by": DRAFTER}, {}):
        rated = await _call(
            host,
            "label_queue_rate",
            campaign_id=fixture.campaign.id,
            handle=handle,
            person=PERSON,
            verdicts={f"A/{DIM.name}": "4"},
            **cast("dict[str, Any]", extra),
        )
        assert not rated.is_error, rated.text
    assert sorted(rating.labelled_by for rating in _ratings(host)) == ["confirmed_draft", "person"]
    after = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    assert after["labelled"] == {"person": 1}, "a person's own label names the item, over the draft"


# --- a pair, on a blind read ---------------------------------------------------------------------------------------


async def _pair_read(host: OpsHost, fixture: OpsFixture) -> str:
    held = {result.variant_key for result in _results(host, fixture)}
    probe = await _call(host, "blind_read_create", campaign_id=fixture.campaign.id)
    assert not probe.is_error, probe.text
    control = probe.structured["arms"][0]["key"]
    (candidate,) = held - {control}
    created = await _call(host, "blind_read_create", campaign_id=fixture.campaign.id, candidate=candidate)
    assert not created.is_error, created.text
    return str(created.structured["read_id"])


async def test_a_blind_read_s_pair_item_round_trips_through_the_queue() -> None:
    host, fixture = _world()
    read_id = await _pair_read(host, fixture)

    queue = await _queue(host, read_id=read_id, limit=200)

    assert queue["source"] == "blind_read" and queue["order"] == "drawn_order"
    pair = next(item for item in queue["items"] if item["kind"] == "pair")
    assert [output["slot"] for output in pair["outputs"]] == ["A", "B"]
    assert pair["ask"]["preference"] is True and pair["ask"]["verdicts"] == [DIM.name]
    assert _unblinding(host, fixture, queue) == []
    sheet = await _call(host, "blind_read_sheet", read_id=read_id)
    assert [item["item"] for item in sheet.structured["items"]] == [item["handle"] for item in queue["items"]]

    refused = await _call(
        host, "label_queue_rate", read_id=read_id, handle=pair["handle"], person=PERSON, prefer="B", draft_by=DRAFTER
    )
    assert refused.is_error and refused.refusal.status == 422, refused.text
    rated = await _call(
        host,
        "label_queue_rate",
        read_id=read_id,
        handle=pair["handle"],
        person=PERSON,
        verdicts={f"A/{DIM.name}": "2", f"B/{DIM.name}": "4"},
        prefer="B",
    )
    assert not rated.is_error, rated.text
    assert rated.structured == {
        "handle": pair["handle"],
        "labelled_by": "person",
        "recorded": "blind_read_answer",
        "rater": PERSON,
        "replaced": None,
    }
    read, _ = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None
    (answer,) = read.answers
    assert (answer.item, answer.rater, answer.made_by, answer.prefer) == (pair["handle"], PERSON, "person", "B")
    assert answer.collected_by == CALLER.identity
    after = await _queue(host, read_id=read_id, limit=200)
    assert pair["handle"] not in [item["handle"] for item in after["items"]]
    assert after["labelled"] == {"person": 1} and after["total"] == queue["total"] - 1


async def test_two_people_label_one_read_each_down_the_whole_drawn_order() -> None:
    """Flips if what one person answered leaves another's queue: the second person started past the first's answers, so
    theirs was no random sample of the read, and no output was read by two people."""
    host, fixture = _world()
    read_id = await _pair_read(host, fixture)
    drawn = [item["handle"] for item in (await _queue(host, read_id=read_id, limit=200))["items"]]
    for person in (PERSON, "bo@example.com"):
        for expected in drawn[:2]:
            (item,) = (await _queue(host, read_id=read_id, rater=person, limit=1))["items"]
            assert item["handle"] == expected, f"{person} is served the drawn order from its top"
            verdicts = {f"{output['slot']}/{DIM.name}": "3" for output in item["outputs"]}
            answer = {"verdicts": verdicts, **({"prefer": "tie"} if item["kind"] == "pair" else {})}
            rated = await _call(
                host,
                "label_queue_rate",
                read_id=read_id,
                handle=expected,
                person=person,
                **cast("dict[str, Any]", answer),
            )
            assert not rated.is_error, rated.text

    read, _ = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None
    assert {person: read_sample(read, person).sample for person in (PERSON, "bo@example.com")} == {
        PERSON: "random",
        "bo@example.com": "random",
    }
    shared = await _queue(host, read_id=read_id, limit=200)
    assert [item["handle"] for item in shared["items"]] == drawn[2:], "with no rater, what anyone answered is left out"
    judged = await _call(host, "label_queue_list", campaign_id=fixture.campaign.id, rater=PERSON)
    assert judged.is_error and judged.refusal.status == 422, judged.text


async def test_a_label_says_the_name_its_person_s_queue_is_asked_by() -> None:
    """Flips if a caller who spells a person their own way cannot learn the host's name for them: their queue, asked
    by the caller's spelling, served the item they had just answered, for good."""
    host, fixture = _world()
    read_id = await _pair_read(host, fixture)
    (item,) = (await _queue(host, read_id=read_id, limit=1))["items"]
    verdicts = {f"{output['slot']}/{DIM.name}": "3" for output in item["outputs"]}
    answer = {"verdicts": verdicts, **({"prefer": "tie"} if item["kind"] == "pair" else {})}
    rated = await _call(
        host,
        "label_queue_rate",
        read_id=read_id,
        handle=item["handle"],
        person=PERSON.upper(),
        **cast("dict[str, Any]", answer),
    )
    assert not rated.is_error, rated.text

    mine = await _queue(host, read_id=read_id, rater=rated.structured["rater"], limit=1)

    assert rated.structured["rater"] == PERSON
    assert mine["items"][0]["handle"] != item["handle"]


async def test_a_blind_read_s_answer_is_refused_unattested_and_a_closed_read_is_no_queue() -> None:
    host, fixture = _world()
    read_id = await _pair_read(host, fixture)
    queue = await _queue(host, read_id=read_id, limit=1)
    handle = queue["items"][0]["handle"]

    refused = await _call(
        _with(host, attests_person=None), "label_queue_rate", read_id=read_id, handle=handle, person=PERSON, prefer="A"
    )
    assert refused.is_error and refused.refusal.status == 403, refused.text
    read, _ = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None
    assert read.answers == []

    closed = await _call(host, "blind_read_close", read_id=read_id)
    assert not closed.is_error, closed.text
    gone = await _call(host, "label_queue_list", read_id=read_id)
    assert gone.is_error and gone.refusal.status == 409, gone.text


# --- per operation -------------------------------------------------------------------------------------------------


def _queue_for_own_session_only(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """A host's check that vouches the label queue only for a person's own session, and relays the rest in good
    faith: :data:`CALLER` may relay anyone's rating or blind-read answer, never their queue label."""
    if operation == "label_queue_rate":
        return person if caller == person else None
    return person.lower() if caller == CALLER.identity else None


async def test_a_host_vouching_one_operation_and_not_another_refuses_the_first_and_records_the_second() -> None:
    host, fixture = _world()
    host = _with(host, attests_person=_queue_for_own_session_only)
    judged = sorted(_results(host, fixture), key=lambda result: result.id)[0]
    read_id = await _pair_read(host, fixture)
    (item, *_) = (await _queue(host, read_id=read_id, limit=1))["items"]
    answer = {"verdicts": {f"A/{DIM.name}": "2", f"B/{DIM.name}": "4"}, "prefer": "B"}

    judged_label = {"campaign_id": fixture.campaign.id, "handle": _handle(judged), "verdicts": {f"A/{DIM.name}": "2"}}
    for label in (judged_label, {"read_id": read_id, "handle": item["handle"], **answer}):
        refused = await _call(host, "label_queue_rate", person=PERSON, **label)
        assert refused.is_error and refused.refusal.status == 403, refused.text
        assert "label_queue_rate" in refused.text, "the refusal names the operation refused"
    read, _ = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None
    assert _ratings(host) == [] and read.answers == [], "nothing is written for the refused operation"

    rated = await _call(
        host,
        "result_rate_person",
        result_id=judged.id,
        rubric_dim=DIM.name,
        score=2,
        rating_reason="two fields out of place",
        person=PERSON,
        rating_source="review-desk",
    )
    answered = await _call(
        host, "blind_read_answer", read_id=read_id, item=item["handle"], person=PERSON, **cast("dict[str, Any]", answer)
    )

    assert not rated.is_error, rated.text
    assert not answered.is_error, answered.text
    (rating,) = _ratings(host)
    assert (rating.result_id, rating.rater, rating.rater_kind) == (judged.id, PERSON, "person")
    read, _ = off_loop(host.eval_host.storage.load_blind_read_with_etag, read_id, TOYHOST_SCOPE)
    assert read is not None
    (recorded,) = read.answers
    assert (recorded.item, recorded.rater, recorded.collected_by) == (item["handle"], PERSON, CALLER.identity)


async def test_a_person_s_own_session_labels_through_the_queue_where_a_relay_may_not() -> None:
    host, fixture = _world()
    host = _with(host, attests_person=_queue_for_own_session_only)
    own = Caller(scope_id=TOYHOST_SCOPE, identity=PERSON)
    handle = (await _queue(host, campaign_id=fixture.campaign.id, limit=1))["items"][0]["handle"]

    rated = await _call(
        host,
        "label_queue_rate",
        own,
        campaign_id=fixture.campaign.id,
        handle=handle,
        person=PERSON,
        verdicts={f"A/{DIM.name}": "3"},
    )

    assert not rated.is_error, rated.text
    (rating,) = _ratings(host)
    assert (rating.rater, rating.rater_kind, rating.collected_by) == (PERSON, "person", PERSON)


# --- the actions ---------------------------------------------------------------------------------------------------


async def test_the_source_is_exactly_one_of_a_campaign_runs_or_a_read() -> None:
    host, fixture = _world()
    for source in ({}, {"campaign_id": fixture.campaign.id, "run_ids": fixture.campaign.run_ids}):
        outcome = await _call(host, "label_queue_list", **cast("dict[str, Any]", source))
        assert outcome.is_error and outcome.refusal.status == 422, outcome.text
    by_runs = await _queue(host, run_ids=fixture.campaign.run_ids, limit=200)
    by_campaign = await _queue(host, campaign_id=fixture.campaign.id, limit=200)
    assert [item["handle"] for item in by_runs["items"]] == [item["handle"] for item in by_campaign["items"]]


def test_both_actions_mount_on_the_standard_tool_with_their_classes() -> None:
    evals = _evals()
    listed, rate = evals.action("label_queue_list"), evals.action("label_queue_rate")
    assert listed is not None and rate is not None
    assert (listed.permission, listed.paged, rate.permission) == ("read", True, "write")
    schema = evals.input_schema()["properties"]
    for name in ("handle", "draft_by", "read_id", "verdicts", "prefer"):
        assert schema[name]["description"], name
