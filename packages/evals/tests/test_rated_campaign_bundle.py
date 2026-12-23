"""A campaign whose results people rated through the actions assembles its bundle, with what they said in it (#1566).

Every step is the one a host takes: the run is judged through the real runner, a person's rating of a whole result goes
through ``result_rate_person`` and their label of a unit through the label queue, and the campaign's bundle is the
report's. So the rating is in the shape the action stores, its rated content with it, never one built by hand: that
shape is the one a bundle could not be assembled over from #1062 until 2026-12-16.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from packages.evals.tests.factories import make_aspect_campaign
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, ops_fixture
from packages.evals.tests.unit_rubric_support import CELL_DIM, UNIT_DIM, ferry_cut, ferry_template, stored_unit_run
from threetears.evals.actions import eval_catalogue, standard_tools
from threetears.evals.analysis.service import assemble_campaign_bundle

PERSON = "ana@example.com"


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    return (
        person
        if (caller, operation)
        in {
            (CALLER.identity, "result_rate_person"),
            (CALLER.identity, "label_queue_rate"),
        }
        else None
    )


async def test_a_campaign_rated_through_the_actions_assembles_with_both_kinds_of_label() -> None:
    fixture = off_loop(ops_fixture)
    launch = fixture.host.launch
    host = replace(fixture.host, launch=replace(launch, eval_host=replace(launch.eval_host, attests_person=_attests)))
    template = ferry_template(rubric=True).model_copy(update={"scope_id": TOYHOST_SCOPE})
    run = await stored_unit_run(host.eval_host, template, [[ferry_cut("It leaves at 06:40.", "It leaves at noon.")]])
    campaign = make_aspect_campaign(
        scope_id=TOYHOST_SCOPE, run_ids=[run.id], subject_id=run.subject_snapshot.subject_id
    )
    storage = host.eval_host.storage
    off_loop(storage.save_campaign, campaign)
    (result,) = off_loop(storage.query_eval_results_by_run, run.id, TOYHOST_SCOPE)
    tool = {tool.name: tool for tool in eval_catalogue().mount_all(standard_tools())}["evals"]

    async def act(action: str, **params: Any) -> Any:
        outcome = await tool.call({"action": action, **params}, host=host, caller=CALLER)
        assert not outcome.is_error, outcome.text
        return outcome.structured

    def evidence() -> Any:
        (aspect,) = off_loop(assemble_campaign_bundle, host.eval_host, campaign.id, TOYHOST_SCOPE).aspects
        assert aspect.evidence is not None
        return aspect, aspect.evidence

    _, before = evidence()
    await act(
        "result_rate_person",
        result_id=result.id,
        rubric_dim=CELL_DIM,
        score=4,
        rating_reason="calm enough",
        person=PERSON,
        rating_source="review",
    )
    (rating,) = off_loop(storage.query_calibration_ratings, TOYHOST_SCOPE)
    assert rating.rated is not None, f"the control: the shape the action stores ({rating.rated_withheld})"
    rated_bundle, rated = evidence()
    queue = await act("label_queue_list", run_ids=[run.id], criteria=[UNIT_DIM])
    await act(
        "label_queue_rate",
        run_ids=[run.id],
        handle=queue["items"][0]["handle"],
        person=PERSON,
        verdicts={f"A/{UNIT_DIM}": "pass"},
    )
    (unit_rating,) = off_loop(storage.query_unit_ratings, TOYHOST_SCOPE)
    assert unit_rating.rated is not None, unit_rating.rated_withheld
    labelled_bundle, labelled = evidence()

    assert (before.n_ratings, rated.n_ratings, labelled.n_ratings) == (0, 1, 1)
    assert [row.rubric_dim for row in rated_bundle.judge_agreement.dimensions] == [CELL_DIM]
    assert (before.unit_ratings, rated.unit_ratings) == (None, None) and labelled.unit_ratings is not None
    assert [row.rubric_dim for row in labelled_bundle.unit_judge_agreement.dimensions] == [UNIT_DIM]
    assert len({before.ratings, rated.ratings}) == 2 and labelled.ratings == rated.ratings
