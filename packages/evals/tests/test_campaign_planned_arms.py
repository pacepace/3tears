"""An arm is declared before any run of it, by its levels on the campaign's axes, and each run joins the arm it is of.

A control and a margin named before the first result are a planned test; named after it, they were chosen with the
readings in view, which the page says. Pinned here, over the toy host's own runs:

- **The whole declaration is written before any run**, and then nothing on it reads as set late; anything named once
  results exist still does.
- **A run joins the arm whose levels and set-up it carries.** The first fixes the arm's stack: a later one that differs
  is refused naming the lever, and one at no declared arm is refused naming the arms.
- **Two runs joining at once** are each read against what the other left.
- **An arm no run joined is said**, on the page and in the bundle's declaration.
- **A campaign that declares no arm ahead is stored, read and fingerprinted as it was.**
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.actions import MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis.campaigns import (
    add_runs_to_campaign,
    create_campaign,
    remove_runs_from_campaign,
    set_campaign_control,
    update_campaign,
)
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.service import assemble_campaign_bundle, campaign_report
from threetears.evals.kernel import EvalCampaign, EvalStorage
from threetears.evals.kernel.errors import ConflictError, ValidationFailedError
from threetears.evals.kernel.metrics import MATCH_MEASURE
from threetears.evals.run.curation import delete_run
from threetears.evals.schema import EvalRun, SweepableValue
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.fixtures.toyhost.campaign import TOYHOST_AXIS, TOYHOST_NARROW, TOYHOST_WIDE
from packages.evals.tests.fixtures.toyhost.corpus import (
    TOYHOST_SCOPE,
    TOYHOST_SUBJECT,
    toyhost_batch,
    toyhost_measurements,
)
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, OpsFixture, ops_fixture

#: A time after any this process stamps, for results scored once a campaign is declared.
_LATER = "2999-01-01T00:00:00+00:00"
#: What a page says of criteria set after their results.
_SAID_LATE = "not fixed in advance"
_BEHAVIOR = "extract_invoice_fields"
_NARROW, _WIDE = str(TOYHOST_NARROW), str(TOYHOST_WIDE)
_ARMS = [
    {"label": "narrow", "role": "control", "coordinates": {TOYHOST_AXIS: TOYHOST_NARROW}},
    {"label": "wide", "coordinates": {TOYHOST_AXIS: TOYHOST_WIDE}},
]


def _axis(axis_id: str, *levels: Any) -> dict[str, Any]:
    return {"axis_id": axis_id, "values": [{"content": level, "display": str(level)} for level in levels]}


def _aspect(*axes: dict[str, Any], **fields: Any) -> dict[str, Any]:
    design = {
        "axes": list(axes) or [_axis(TOYHOST_AXIS, TOYHOST_NARROW, TOYHOST_WIDE)],
        "held_fixed": {"stimulus": "controlled", "apparatus": "witnessed"},
    }
    return {"label": "extract", "margin": 5, "design": design, **fields}


def _create(storage: EvalStorage, **definition: Any) -> EvalCampaign:
    adopts = definition.pop("aspects_from", ())
    return create_campaign(
        storage,
        {
            "name": "chunk width",
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "behavior": _BEHAVIOR,
            "question": "Does the wider chunk extract as well?",
            **({} if adopts else {"aspects": [_aspect()], "arms": _ARMS}),
            **definition,
        },
        scope_id=TOYHOST_SCOPE,
        created_by="op",
        profile=toyhost_profile(),
        aspects_from=adopts,
    )


def _run(
    storage: EvalStorage,
    run_id: str,
    width: int,
    *,
    scored_at: str | None = _LATER,
    replicate: int | None = None,
    accuracy: float = 0.9,
    **levers: Any,
) -> EvalRun:
    """A stored toy-host run at one chunk width, scored at ``scored_at``, or not scored yet where None."""
    settings: dict[str, Any] = {"retriever_top_k": 3, "extraction_schema": "v1", **levers}
    batch = toyhost_batch(chunk_tokens=width, **settings).model_copy(update={"id": run_id})
    if replicate is not None:
        batch = batch.model_copy(update={"apparatus_settings": {"replicate": replicate}})
    storage.save_eval_run(batch)
    if scored_at is not None:
        _score(storage, batch, scored_at=scored_at, accuracy=accuracy)
    return batch


def _score(storage: EvalStorage, run: EvalRun, *, scored_at: str = _LATER, accuracy: float = 0.9) -> None:
    for index, result in enumerate(
        toyhost_measurements(run, profile=toyhost_profile(), cost_usd=0.02, total_ms=900.0, field_accuracy=accuracy)
    ):
        storage.save_eval_result(result.model_copy(update={"id": f"{run.id}-{index}", "scored_at": scored_at}))


def _join(storage: EvalStorage, campaign: EvalCampaign, *run_ids: str) -> EvalCampaign:
    return add_runs_to_campaign(storage, campaign.id, TOYHOST_SCOPE, list(run_ids), profile=toyhost_profile())


def _update(storage: EvalStorage, campaign: EvalCampaign, **updates: Any) -> EvalCampaign:
    return update_campaign(storage, campaign.id, TOYHOST_SCOPE, updates, updated_by="op", profile=toyhost_profile())


def _late(storage: EvalStorage, campaign: EvalCampaign) -> list[str]:
    bundle = assemble_campaign_bundle(_host(storage), campaign.id, TOYHOST_SCOPE)
    return [late.criterion for aspect in bundle.aspects for late in aspect.reading_scope.late_criteria]


def _beaten_to_it(monkeypatch: pytest.MonkeyPatch, storage: EvalStorage, other: Callable[[], object]) -> list[int]:
    """Have ``other`` write just before ``storage``'s next campaign save, as another process would.

    :return: One entry per save ``storage`` attempted.
    """
    save = storage.save_campaign
    attempts: list[int] = []

    def beaten(campaign: EvalCampaign, **condition: Any) -> None:
        attempts.append(len(attempts) + 1)
        if len(attempts) == 1:
            other()
        save(campaign, **condition)

    monkeypatch.setattr(storage, "save_campaign", beaten)
    return attempts


def _host(storage: EvalStorage) -> Any:
    return replace(ops_fixture().host.eval_host, storage=storage)


def _page(storage: EvalStorage, campaign: EvalCampaign) -> str:
    return campaign_report_markdown(campaign_report(_host(storage), campaign.id, TOYHOST_SCOPE))


@pytest.fixture
def storage() -> EvalStorage:
    return EvalStorage(InMemoryDocumentStore())


# --------------------------------------------------------------------------- declared first


def test_a_campaign_declares_its_control_candidate_margin_and_floor_before_any_run(storage: EvalStorage) -> None:
    campaign = _create(storage, floors=[{"aspect": "extract", "clause": {"kind": "rate_drop", "max_points": 3}}])

    assert campaign.run_ids == [] and campaign.arms == [], "no run, so no arm has a stack yet"
    assert [(arm.label, arm.role) for arm in campaign.named_arms] == [("narrow", "control"), ("wide", "candidate")]
    assert {arm.named_at for arm in campaign.planned_arms} == {campaign.declared_at}
    assert (
        campaign.planned_arms[0].coordinates[TOYHOST_AXIS].content_hash
        == SweepableValue.of(256, display="256").content_hash
    )


@pytest.mark.parametrize("question", ["", "Does the wider chunk extract as well?"], ids=["no question", "a question"])
def test_the_looks_a_design_plans_are_read_whether_or_not_a_question_is_asked(
    storage: EvalStorage, question: str
) -> None:
    """The design is dated when it is declared, asked or not, so a plan made before the first result is in force."""
    planned = _aspect()
    planned["design"]["planned_looks"] = 2
    campaign = _create(storage, question=question, aspects=[planned])
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-wide", TOYHOST_WIDE)
    joined = _join(storage, campaign, "run-narrow", "run-wide")

    (aspect,) = assemble_campaign_bundle(_host(storage), joined.id, TOYHOST_SCOPE).aspects

    looks = aspect.reading_scope.looks
    assert looks is not None and (looks.planned, looks.taken, looks.late_plan) == (2, 1, None)


def test_declared_before_the_first_result_nothing_reads_as_set_late(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-wide", TOYHOST_WIDE)
    joined = _join(storage, campaign, "run-wide", "run-narrow")

    assert [(arm.label, arm.role, arm.named_at) for arm in joined.arms] == [
        ("narrow", "control", campaign.declared_at),
        ("wide", "candidate", campaign.declared_at),
    ], "the control first, whichever run joined first, and dated when it was declared"
    assert _late(storage, joined) == []
    assert _SAID_LATE not in _page(storage, joined)


def test_what_a_pass_is_made_of_is_declared_in_the_same_create_and_is_not_late(storage: EvalStorage) -> None:
    aspect = _aspect()
    aspect["design"]["pass_checks"] = [MATCH_MEASURE]
    campaign = _create(storage, aspects=[aspect])
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-wide", TOYHOST_WIDE)
    joined = _join(storage, campaign, "run-wide", "run-narrow")

    assert joined.aspects[0].design is not None and joined.aspects[0].design.pass_checks == [MATCH_MEASURE]
    assert joined.aspects[0].pass_checks_declared_at is None, "declared with the aspect, so at its time"
    assert _late(storage, joined) == []


def test_pass_checks_set_on_a_finished_round_are_dated_then_and_nothing_else_is(storage: EvalStorage) -> None:
    """The one way a finished campaign's stored results are read under another pass: adopted, with nothing run again."""
    source = _create(storage)
    after = source.declared_at
    assert after is not None
    _run(storage, "run-narrow", TOYHOST_NARROW, scored_at=after)
    _run(storage, "run-wide", TOYHOST_WIDE, scored_at=after)
    _join(storage, source, "run-wide", "run-narrow")

    adopted = _create(storage, aspects_from=[source.id], question="", pass_checks={"extract": [MATCH_MEASURE]})

    (aspect,) = adopted.aspects
    assert aspect.asked_at == source.aspects[0].asked_at and aspect.pass_checks_declared_at is not None
    assert _late(storage, adopted) == ["pass_rule"]
    page = _page(storage, adopted)
    assert "The rule for what counts as a pass on extract was set after the results there existed" in page
    assert _late(storage, source) == [], "the source reads as it did"


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"elsewhere": [MATCH_MEASURE]}, "pass_checks names 'elsewhere', which is no adopted aspect"),
        ({"extract": ["cost_usd"]}, "'cost_usd' is not graded pass or fail"),
        ({"extract": [MATCH_MEASURE, MATCH_MEASURE]}, "more than once"),
    ],
    ids=["no adopted aspect", "no check", "repeated"],
)
def test_pass_checks_an_adopted_aspect_cannot_hold_are_refused(
    storage: EvalStorage, given: dict[str, list[str]], said: str
) -> None:
    source = _create(storage)
    with pytest.raises(ValidationFailedError, match=said):
        _create(storage, aspects_from=[source.id], question="", pass_checks=given)


@pytest.mark.parametrize("ahead", [True, False], ids=["declared ahead", "from runs"])
def test_what_is_declared_once_results_exist_reads_as_set_late(storage: EvalStorage, ahead: bool) -> None:
    """Coordinates over runs already scored are the same late choice a control named from one of them is."""
    before = "2026-03-14T09:30:00+00:00"
    _run(storage, "run-narrow", TOYHOST_NARROW, scored_at=before)
    _run(storage, "run-wide", TOYHOST_WIDE, scored_at=before)
    arms = _ARMS if ahead else [{"label": "narrow", "role": "control", "from_run_ids": ["run-narrow"]}]

    campaign = _create(storage, arms=arms, aspects=[_aspect(run_ids=["run-narrow", "run-wide"])])

    assert campaign.control is not None and campaign.control.label == "narrow"
    assert {"margin", "control"} <= set(_late(storage, campaign))
    assert _SAID_LATE in _page(storage, campaign)


def test_a_candidate_made_the_control_after_its_results_is_a_control_named_then(storage: EvalStorage) -> None:
    """A candidate declared ahead was not a control declared ahead: made one later, here or at adoption, it is late."""
    candidates = [{"label": arm["label"], "coordinates": arm["coordinates"]} for arm in _ARMS]
    aspect = _aspect()
    del aspect["margin"]
    campaign = _create(storage, arms=candidates, aspects=[aspect])
    _run(storage, "run-narrow", TOYHOST_NARROW, scored_at=campaign.declared_at)
    _run(storage, "run-wide", TOYHOST_WIDE, scored_at=campaign.declared_at)
    _join(storage, campaign, "run-narrow", "run-wide")

    adopted = _create(
        storage,
        aspects_from=[campaign.id],
        question="",
        arms=[{"label": "narrow", "role": "control", "from_run_ids": ["run-narrow"]}],
    )
    here = set_campaign_control(
        storage, campaign.id, TOYHOST_SCOPE, "run-narrow", set_by="op", profile=toyhost_profile()
    )

    for controlled in (adopted, here):
        assert controlled.control is not None and controlled.control.label == "narrow"
        assert [(arm.label, arm.role) for arm in controlled.planned_arms] == [
            ("narrow", "control"),
            ("wide", "candidate"),
        ]
        assert "control" in _late(storage, controlled)


# --------------------------------------------------------------------------- which arm a run is of


def test_a_run_at_no_declared_arm_is_refused_naming_the_arms(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-512", 512)

    with pytest.raises(ValidationFailedError) as refused:
        _join(storage, campaign, "run-narrow", "run-512")

    said = str(refused.value)
    assert "'run-512', at chunk_tokens=512tok, is a run of no arm" in said
    assert "'narrow' at chunk_tokens=256; 'wide' at chunk_tokens=1024" in said
    held = storage.load_campaign(campaign.id, TOYHOST_SCOPE)
    assert held is not None and held.run_ids == [] and held.arms == [], "all or nothing"


def test_a_run_of_another_stack_is_refused_naming_the_lever_that_differs(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "first", TOYHOST_NARROW)
    _run(storage, "again", TOYHOST_NARROW)
    _run(storage, "other", TOYHOST_NARROW, extraction_schema="v2")
    _join(storage, campaign, "first", "again")

    with pytest.raises(ValidationFailedError, match=r"extraction_schema \(this run '.* v2', the arm '.* v1'\)"):
        _join(storage, campaign, "other")


def test_two_stacks_of_one_arm_are_refused_in_one_write_too(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "first", TOYHOST_NARROW)
    _run(storage, "other", TOYHOST_NARROW, extraction_schema="v2")

    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(storage, campaign, "first", "other")


def test_two_runs_joining_at_once_are_read_against_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """The write that lands second is applied again to what the first left: it sees the stack the first fixed."""
    store = InMemoryDocumentStore()
    mine, theirs = EvalStorage(store), EvalStorage(store)
    campaign = _create(mine)
    _run(mine, "wide", TOYHOST_WIDE)
    _run(mine, "first", TOYHOST_NARROW)
    _run(mine, "other", TOYHOST_NARROW, extraction_schema="v2")

    attempts = _beaten_to_it(monkeypatch, mine, lambda: _join(theirs, campaign, "first"))
    both = _join(mine, campaign, "wide")

    assert len(attempts) == 2 and set(both.run_ids) == {"first", "wide"}
    assert [arm.label for arm in both.arms] == ["narrow", "wide"]

    again = _create(mine)
    monkeypatch.undo()
    _beaten_to_it(monkeypatch, mine, lambda: _join(theirs, again, "first"))
    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(mine, again, "other")


def test_a_design_of_two_axes_takes_a_level_of_each(storage: EvalStorage) -> None:
    axes = [_axis(TOYHOST_AXIS, TOYHOST_NARROW, TOYHOST_WIDE), _axis("retriever_top_k", 3, 5)]
    arms = [
        {"label": "today", "role": "control", "coordinates": {TOYHOST_AXIS: _NARROW, "retriever_top_k": 3}},
        {"label": "both", "coordinates": {TOYHOST_AXIS: _WIDE, "retriever_top_k": 5}},
    ]
    with pytest.raises(ValidationFailedError, match="names no level of 'retriever_top_k'"):
        _create(storage, aspects=[_aspect(*axes)], arms=[{"label": "today", "coordinates": {TOYHOST_AXIS: 256}}])

    campaign = _create(storage, aspects=[_aspect(*axes)], arms=arms)
    _run(storage, "today", TOYHOST_NARROW)
    _run(storage, "both", TOYHOST_WIDE, retriever_top_k=5)
    _run(storage, "half", TOYHOST_WIDE)

    assert [arm.label for arm in _join(storage, campaign, "today", "both").arms] == ["today", "both"]
    with pytest.raises(ValidationFailedError, match="chunk_tokens=1024tok, retriever_top_k=3, is a run of no arm"):
        _join(storage, campaign, "half")


def test_an_arm_set_up_twice_is_declared_and_both_set_ups_are_one_stack(storage: EvalStorage) -> None:
    """Control, candidate and the control's A/A arm, three cells declared ahead."""
    again = {"label": "narrow again", "coordinates": {TOYHOST_AXIS: TOYHOST_NARROW, "replicate": 2}}
    campaign = _create(storage, arms=[*_ARMS, again])
    _run(storage, "aa", TOYHOST_NARROW, replicate=2)
    _run(storage, "drifted", TOYHOST_NARROW, extraction_schema="v2")
    _run(storage, "control", TOYHOST_NARROW, replicate=1)
    _run(storage, "wide", TOYHOST_WIDE, replicate=1)
    _run(storage, "wide-aa", TOYHOST_WIDE, replicate=2)

    held = _join(storage, campaign, "aa")
    assert [arm.label for arm in held.arms] == ["narrow"], "the second set-up says what the arm's stack is"
    assert [arm.label for arm in held.arms_without_runs] == ["narrow", "wide"]
    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(storage, campaign, "drifted")
    with pytest.raises(ValidationFailedError, match="replicate=2, is a run of no arm"):
        _join(storage, campaign, "wide-aa")

    held = _join(storage, campaign, "control", "wide")
    assert {arm.label: arm.run_ids for arm in held.planned_arms} == {
        "narrow": ["control"],
        "wide": ["wide"],
        "narrow again": ["aa"],
    }
    bundle = assemble_campaign_bundle(_host(storage), campaign.id, TOYHOST_SCOPE)
    assert [arm.label for arm in bundle.arms] == ["narrow", "wide"]
    assert _late(storage, held) == []
    assert "on no arm it declares" not in _page(storage, held), "an arm set up twice is on an arm"


# --------------------------------------------------------------------------- an arm no run joined


def test_a_candidate_no_run_joined_is_said_and_the_rest_reads(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _join(storage, campaign, "run-narrow")

    bundle = assemble_campaign_bundle(_host(storage), campaign.id, TOYHOST_SCOPE)
    assert [(arm.label, arm.run_ids) for arm in bundle.declaration.planned_arms] == [
        ("narrow", ["run-narrow"]),
        ("wide", []),
    ]
    assert "Declared, and not measured: wide (a candidate)." in _page(storage, campaign)


def test_a_control_no_run_joined_is_said_and_its_margin_waits(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "run-wide", TOYHOST_WIDE)
    _join(storage, campaign, "run-wide")

    page = _page(storage, campaign)

    assert "Declared, and not measured: narrow (the control)." in page
    assert "The control, narrow, has no run on it yet, so a margin of 5 points" in page
    assert "names no control" not in page


# --------------------------------------------------------------------------- runs held on no arm


def _added_by_an_earlier_version(storage: EvalStorage, *run_ids: str) -> EvalCampaign:
    """A campaign whose runs a process that knew of no arm declared ahead added: its aspect holds them, no arm does."""
    campaign = _create(storage)
    (aspect,) = campaign.aspects
    held = aspect.model_copy(update={"run_ids": list(run_ids)})
    storage.save_campaign(campaign.model_copy(update={"aspects": [held]}))
    return campaign


def test_runs_held_on_no_arm_are_said_and_join_their_arms_when_added_again(storage: EvalStorage) -> None:
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-wide", TOYHOST_WIDE)
    campaign = _added_by_an_earlier_version(storage, "run-narrow", "run-wide")

    page = _page(storage, campaign)
    assert "Declared, and no run is on them yet: narrow (the control), wide (a candidate)." in page
    assert "holds runs that are on no arm it declares" in page and "Add them again (campaign_runs_add)" in page
    assert "holds no run of them" not in page

    placed = _join(storage, campaign, "run-narrow", "run-wide")
    assert {arm.label: arm.run_ids for arm in placed.planned_arms} == {"narrow": ["run-narrow"], "wide": ["run-wide"]}
    assert placed.run_ids == ["run-narrow", "run-wide"], "a run held already is not held twice"
    page = _page(storage, campaign)
    assert "on no arm it declares" not in page and "Declared, and no" not in page
    assert _join(storage, campaign, "run-narrow").planned_arms == placed.planned_arms


@pytest.mark.parametrize(
    ("levers", "said"), [({"width": 4096}, "is a run of no arm"), ({"extraction_schema": "v2"}, "extraction_schema")]
)
def test_a_run_held_on_no_arm_is_refused_one_as_a_new_run_is(
    storage: EvalStorage, levers: dict[str, Any], said: str
) -> None:
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "stray", **{"width": TOYHOST_NARROW, **levers})
    campaign = _added_by_an_earlier_version(storage, "run-narrow", "stray")
    _join(storage, campaign, "run-narrow")
    with pytest.raises(ValidationFailedError, match=said):
        _join(storage, campaign, "stray")


# --------------------------------------------------------------------------- runs that leave


def test_a_mislaunched_run_taken_out_before_any_result_frees_its_arm(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "wrong", TOYHOST_NARROW, extraction_schema="v2", scored_at=None)
    _run(storage, "right", TOYHOST_NARROW)
    _join(storage, campaign, "wrong")
    remove_runs_from_campaign(storage, campaign.id, TOYHOST_SCOPE, ["wrong"])

    held = _join(storage, campaign, "right")

    assert held.control is not None and held.control.levers is not None
    assert held.control.levers["extraction_schema"].display == "field schema v1"
    assert held.control.named_at == campaign.declared_at
    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(storage, campaign, "wrong")


@pytest.mark.parametrize("gone", ["removed", "deleted"])
def test_a_run_that_left_once_its_result_could_be_seen_keeps_its_arms_stack(storage: EvalStorage, gone: str) -> None:
    """Choosing the stack again after a result was read would be a choice made on it."""
    campaign = _create(storage)
    seen = _run(storage, "seen", TOYHOST_NARROW)
    _run(storage, "other", TOYHOST_NARROW, extraction_schema="v2")
    _run(storage, "same", TOYHOST_NARROW)
    _join(storage, campaign, "seen")
    if gone == "removed":
        remove_runs_from_campaign(storage, campaign.id, TOYHOST_SCOPE, ["seen"])
    else:
        delete_run(storage, seen, TOYHOST_SCOPE, confirm="seen")

    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(storage, campaign, "other")
    assert _join(storage, campaign, "same").run_ids == ["same"]


# --------------------------------------------------------------------------- changing the declaration


def test_the_arms_are_changed_until_a_run_joins_and_never_after(storage: EvalStorage) -> None:
    campaign = _create(storage)
    renamed = [{**_ARMS[0], "label": "today"}, _ARMS[1]]

    changed = _update(storage, campaign, arms=renamed)
    assert [arm.label for arm in changed.named_arms] == ["today", "wide"]
    assert changed.planned_arms[0].named_at == changed.declared_at != campaign.declared_at

    _run(storage, "run-narrow", TOYHOST_NARROW)
    held = _join(storage, campaign, "run-narrow")
    with pytest.raises(ValidationFailedError, match="before its first run"):
        _update(storage, campaign, arms=_ARMS)
    with pytest.raises(ConflictError, match="frozen"):
        _update(storage, campaign, question="Another question?")
    with pytest.raises(ConflictError, match="frozen"):
        set_campaign_control(storage, campaign.id, TOYHOST_SCOPE, "run-narrow", set_by="op", profile=toyhost_profile())
    assert _update(storage, campaign, name="renamed").planned_arms == held.planned_arms


def test_a_design_amended_under_its_arms_keeps_them_or_says_which_no_longer_fits(storage: EvalStorage) -> None:
    campaign = _create(storage)

    kept = _update(storage, campaign, aspects=[_aspect(_axis(TOYHOST_AXIS, 256, 512, 1024))])
    assert [arm.label for arm in kept.planned_arms] == ["narrow", "wide"]
    assert {arm.named_at for arm in kept.planned_arms} == {kept.declared_at}

    with pytest.raises(ValidationFailedError, match="arm 'wide' is declared at chunk_tokens=1024"):
        _update(storage, campaign, aspects=[_aspect(_axis(TOYHOST_AXIS, 256, 512))])


def test_clearing_the_control_no_run_joined_needs_its_margin_gone_first(storage: EvalStorage) -> None:
    campaign = _create(storage)

    with pytest.raises(ValidationFailedError, match="this campaign names none"):
        set_campaign_control(storage, campaign.id, TOYHOST_SCOPE, None, set_by="op", profile=toyhost_profile())

    aspect = _aspect()
    del aspect["margin"]
    cleared = _update(storage, campaign, aspects=[aspect], arms=[_ARMS[1]])
    assert [arm.label for arm in cleared.named_arms] == ["wide"]


def test_a_named_arm_declared_ahead_takes_a_short_name_its_page_prints(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _update(storage, campaign, arm_short_names={"narrow": "256"})
    _run(storage, "run-narrow", TOYHOST_NARROW)
    joined = _join(storage, campaign, "run-narrow")
    assert joined.control is not None and joined.control.short_name == "256"

    renamed = _update(storage, campaign, arm_short_names={"narrow": "thin"})

    assert renamed.control is not None and renamed.control.short_name == renamed.planned_arms[0].short_name == "thin"


def test_an_adopting_campaign_carries_the_arms_as_they_were_declared(storage: EvalStorage) -> None:
    campaign = _create(storage)
    _run(storage, "run-narrow", TOYHOST_NARROW)
    source = _join(storage, campaign, "run-narrow")

    adopted = _create(storage, aspects_from=[campaign.id], question="")
    again = _create(storage, aspects_from=[campaign.id], question="", arms=_ARMS)

    assert adopted.arms == again.arms == source.arms, "declaring an adopted arm again re-dates nothing"
    assert adopted.planned_arms == again.planned_arms == source.planned_arms
    _run(storage, "other", TOYHOST_NARROW, extraction_schema="v2")
    with pytest.raises(ValidationFailedError, match="extraction_schema"):
        _join(storage, adopted, "other")


# --------------------------------------------------------------------------- what is refused at declaration


@pytest.mark.parametrize(
    ("arm", "said"),
    [
        ({"coordinates": {"retriever_top_k": 3}}, "which no aspect of this campaign declares as an axis"),
        ({"coordinates": {TOYHOST_AXIS: 300}}, "its levels are '256', '1024'"),
        ({"coordinates": {TOYHOST_AXIS: 256}}, "both sit at chunk_tokens=256"),
        ({"coordinates": {TOYHOST_AXIS: 1024, "replicate": 0}}, "replicate is a whole number from 1"),
        ({"coordinates": {TOYHOST_AXIS: 1024, "replicate": 2}}, "no arm is declared there"),
        ({"role": "control", "coordinates": {TOYHOST_AXIS: 1024}}, "one control at most"),
        ({}, "neither its runs nor its coordinates"),
        ({"coordinates": {TOYHOST_AXIS: 1024}, "from_run_ids": ["r"]}, "both its runs and its coordinates"),
    ],
    ids=[
        "undeclared axis",
        "undeclared level",
        "same place",
        "no set-up",
        "no first set-up",
        "two controls",
        "none",
        "both",
    ],
)
def test_an_arm_a_run_could_not_be_told_by_is_refused(storage: EvalStorage, arm: dict[str, Any], said: str) -> None:
    with pytest.raises(ValidationFailedError, match=said):
        _create(storage, arms=[_ARMS[0], {"label": "second", **arm}])


def test_an_exploratory_campaign_has_no_axes_to_declare_an_arm_on(storage: EvalStorage) -> None:
    with pytest.raises(ValidationFailedError, match="no aspect of this campaign declares a design"):
        create_campaign(
            storage,
            {
                "name": "a look",
                "subject_id": TOYHOST_SUBJECT.subject_id,
                "behavior": _BEHAVIOR,
                "aspects": [{"label": "extract"}],
                "arms": [_ARMS[1]],
            },
            scope_id=TOYHOST_SCOPE,
            created_by="op",
            profile=toyhost_profile(),
            exploratory=True,
        )


async def test_a_margin_with_no_control_is_answered_with_arms_that_work() -> None:
    """The refusal's own example, sent back, creates the campaign: the path every transport takes."""
    evals: MountedTool = eval_catalogue().mount_all(standard_tools())[0]
    fixture: OpsFixture = off_loop(ops_fixture)
    call: dict[str, Any] = {
        "action": "campaign_create",
        "name": "declared first",
        "subject_id": TOYHOST_SUBJECT.subject_id,
        "behavior": _BEHAVIOR,
        "question": "Does the wider chunk extract as well?",
        "aspects": [_aspect()],
    }

    refused = await evals.call(call, host=fixture.host, caller=CALLER)
    assert refused.is_error
    assert (
        'campaign_arms: [{label: "current", role: "control", coordinates: {"chunk_tokens": "256"}}, '
        '{label: "new", coordinates: {"chunk_tokens": "1024"}}]'
    ) in refused.text

    created = await evals.call(
        {
            **call,
            "campaign_arms": [
                {"label": "current", "role": "control", "coordinates": {"chunk_tokens": "256"}},
                {"label": "new", "coordinates": {"chunk_tokens": "1024"}},
            ],
        },
        host=fixture.host,
        caller=CALLER,
    )
    assert not created.is_error, created.text
    assert created.structured is not None
    assert created.structured["title"].startswith("current vs new")
    assert [(arm["label"], arm["role"]) for arm in created.structured["arms"]] == [
        ("current", "control"),
        ("new", "candidate"),
    ]


# --------------------------------------------------------------------------- what is unchanged


def test_a_campaign_declaring_no_arm_ahead_is_stored_and_fingerprinted_without_the_field(storage: EvalStorage) -> None:
    _run(storage, "run-narrow", TOYHOST_NARROW)
    _run(storage, "run-wide", TOYHOST_WIDE)
    campaign = _create(
        storage,
        arms=[{"label": "narrow", "role": "control", "from_run_ids": ["run-narrow"]}],
        aspects=[_aspect(run_ids=["run-narrow"])],
    )
    joined = _join(storage, campaign, "run-wide")
    bundle = assemble_campaign_bundle(_host(storage), campaign.id, TOYHOST_SCOPE)

    assert "planned_arms" not in joined.model_dump(mode="json")
    assert "planned_arms" not in bundle.declaration.model_dump(mode="json")
    assert joined.arms == campaign.arms, "a run of no named arm joins as a derived candidate, as it did"
