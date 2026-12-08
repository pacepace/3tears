"""An exploratory campaign names its arms and its reference, and stays exploratory (pacepace/3tears#1438).

Naming what is compared is not a design claim. An operator screening arms with no settled question calls them what
they call them, and says which is the baseline; before this, an exploratory campaign refused ``arms`` and every page
printed each arm under a name computed from its levers. Pinned here:

- **Arms on an exploratory campaign**: labels, short names and one reference, at create and on update (with runs held,
  since nothing is read against them). The labels reach the report input and the page, the reference first and
  marked, and the campaign stays exploratory, its kind and its aspects' contrasts what they were without the names.
- **One baseline word per kind**: a control on an exploratory campaign is refused, saying to mark a reference; a
  reference on a declared campaign is refused, saying to name a control; ``arms`` on a declared campaign's update is
  refused. A question, floor or margin beside ``exploratory`` stays refused (``test_campaign_exploratory.py``).
- **Adopting a screen keeps one baseline**: a declared campaign adopting a screen drops the screen's reference and
  names its own control; an exploratory create naming its own reference drops the screen's.
"""

from __future__ import annotations

from typing import Any

import pytest

from threetears.evals.analysis.campaigns import create_campaign, update_campaign
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel import EvalCampaign
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.ops.analysis import report_read
from packages.evals.tests.fixtures.toyhost.campaign import toyhost_aspect_design
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, TOYHOST_SUBJECT, OpsFixture, ops_fixture
from packages.evals.tests.off_loop import off_loop


def _run_of_each_arm(fixture: OpsFixture) -> list[str]:
    """One run per variant the toy campaign's runs carry, in the order the runs first carry it."""
    storage = fixture.host.eval_host.storage
    by_key: dict[str, str] = {}
    for run_id in fixture.campaign.run_ids:
        for result in off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE):
            by_key.setdefault(result.variant_key, run_id)
    assert len(by_key) == 2, "the toy campaign runs two arms, one run holding each"
    return list(by_key.values())


def _arms(fixture: OpsFixture, *, reference: str | None = "baseline") -> list[dict[str, Any]]:
    first, second = _run_of_each_arm(fixture)
    return [
        {"label": "baseline", "short_name": "C", "from_run_ids": [first], "reference": reference == "baseline"},
        {"label": "tightened overlay", "short_name": "V+", "from_run_ids": [second], "reference": False},
    ]


def _create(
    fixture: OpsFixture, *, exploratory: bool = True, aspects_from: tuple[str, ...] = (), **fields: Any
) -> EvalCampaign:
    """A campaign of the toy runs, or one adopting ``aspects_from``: then a declared one adds an aspect of no run."""
    eval_host = fixture.host.eval_host
    own: dict[str, Any] = (
        {"label": "declared"}
        if aspects_from
        else {"label": fixture.campaign.behavior, "run_ids": list(fixture.campaign.run_ids)}
    )
    if not exploratory:
        own["design"] = toyhost_aspect_design().model_dump(mode="json")
    aspects = [own] if "design" in own or not aspects_from else []
    return off_loop(
        create_campaign,
        eval_host.storage,
        {
            "name": "screen",
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "behavior": fixture.campaign.behavior,
            "aspects": aspects,
            **fields,
        },
        scope_id=TOYHOST_SCOPE,
        created_by=CALLER.identity,
        profile=eval_host.profile,
        exploratory=exploratory,
        aspects_from=aspects_from,
    )


def _update(fixture: OpsFixture, campaign_id: str, updates: dict[str, Any], **keywords: Any) -> EvalCampaign:
    eval_host = fixture.host.eval_host
    return off_loop(
        update_campaign,
        eval_host.storage,
        campaign_id,
        TOYHOST_SCOPE,
        updates,
        updated_by="op",
        profile=eval_host.profile,
        **keywords,
    )


# --- named, and still exploratory -----------------------------------------------------------------------------------


def test_an_exploratory_campaign_names_its_arms_and_its_reference_first() -> None:
    fixture = off_loop(ops_fixture)

    # The candidate listed first by the caller, so the order the store keeps is the reference's, not the caller's.
    created = _create(fixture, arms=list(reversed(_arms(fixture))))

    assert created.exploratory and created.control is None
    assert [arm.label for arm in created.arms] == ["baseline", "tightened overlay"]
    assert created.reference is not None and created.reference.label == "baseline"
    assert [arm.role for arm in created.arms] == ["candidate", "candidate"]


def test_naming_the_arms_adds_no_test_and_leaves_the_kind_a_choice() -> None:
    fixture = off_loop(ops_fixture)
    unnamed = _create(fixture)
    named = _create(fixture, arms=_arms(fixture))

    before = off_loop(assemble_campaign_bundle, fixture.host.eval_host, unnamed.id, TOYHOST_SCOPE)
    after = off_loop(assemble_campaign_bundle, fixture.host.eval_host, named.id, TOYHOST_SCOPE)

    assert before.kind == after.kind == "choice"
    assert after.control() is None
    assert [aspect.design.control_arm for aspect in after.aspects] == [None]
    for read in ("multiple_comparisons", "floor_contrasts", "guardrails"):
        assert [getattr(aspect, read) for aspect in after.aspects] == [getattr(a, read) for a in before.aspects], read


def test_the_labels_and_the_reference_reach_the_report_input_and_the_page() -> None:
    fixture = off_loop(ops_fixture)
    named = _create(fixture, arms=_arms(fixture))
    bundle = off_loop(assemble_campaign_bundle, fixture.host.eval_host, named.id, TOYHOST_SCOPE)

    built = report_input(bundle)
    page = off_loop(report_read, fixture.host.eval_host, named.id, TOYHOST_SCOPE, format="markdown").body

    assert [(arm.id, arm.short_name, arm.reference) for arm in built.arms] == [
        ("baseline", "C", True),
        ("tightened overlay", "V+", False),
    ]
    assert "C vs V+" in page, "the arms line names each arm by the short name it was given"
    assert "| ▸ baseline (%) | tightened overlay (%) |" in page, page


def test_an_update_names_an_exploratory_campaign_s_arms_while_it_holds_runs() -> None:
    fixture = off_loop(ops_fixture)
    created = _create(fixture)
    assert created.run_ids, "the freeze would hold a declaration here"

    named = _update(fixture, created.id, {"arms": _arms(fixture)})
    renamed = _update(fixture, created.id, {"arms": _arms(fixture, reference=None)})

    assert named.reference is not None and named.reference.label == "baseline"
    assert renamed.reference is None and [arm.label for arm in renamed.arms] == ["baseline", "tightened overlay"]
    assert renamed.exploratory


def test_withdrawing_a_declaration_clears_its_control_and_an_exploratory_update_keeps_named_arms() -> None:
    fixture = off_loop(ops_fixture)
    eval_host = fixture.host.eval_host
    declared = off_loop(
        create_campaign,
        eval_host.storage,
        {
            "name": "declared first",
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "behavior": fixture.campaign.behavior,
            "aspects": [
                {"label": fixture.campaign.behavior, "design": toyhost_aspect_design().model_dump(mode="json")}
            ],
        },
        scope_id=TOYHOST_SCOPE,
        created_by=CALLER.identity,
        profile=eval_host.profile,
    )
    withdrawn = _update(fixture, declared.id, {"aspects": [{"label": fixture.campaign.behavior}]}, exploratory=True)
    assert withdrawn.exploratory and withdrawn.arms == []

    screen = _create(fixture, arms=_arms(fixture))
    renamed = _update(fixture, screen.id, {"name": "screen, round 2"})

    assert [arm.label for arm in renamed.arms] == ["baseline", "tightened overlay"]


def test_an_update_naming_the_arms_and_their_short_names_apart_is_refused() -> None:
    fixture = off_loop(ops_fixture)
    created = _create(fixture)

    with pytest.raises(ValidationFailedError) as refused:
        _update(fixture, created.id, {"arms": _arms(fixture), "arm_short_names": {"baseline": "B"}})

    assert "names them short" in str(refused.value) and "leave arm_short_names out" in refused.value.remedy


# --- adopting a screen keeps one baseline ---------------------------------------------------------------------------


def test_a_declared_campaign_adopting_a_screen_names_its_control_and_drops_the_reference() -> None:
    fixture = off_loop(ops_fixture)
    screen = _create(fixture, arms=_arms(fixture))
    _, second = _run_of_each_arm(fixture)

    # The control is the screen's other arm, so the screen's reference arm is adopted as it stands, mark and all.
    declared = _create(
        fixture,
        exploratory=False,
        aspects_from=(screen.id,),
        arms=[{"label": "tightened overlay", "role": "control", "from_run_ids": [second]}],
    )

    assert declared.control is not None and declared.control.label == "tightened overlay"
    assert declared.reference is None and not any(arm.reference for arm in declared.arms)
    assert sorted(arm.label for arm in declared.arms) == ["baseline", "tightened overlay"]


def test_an_exploratory_create_naming_its_own_reference_drops_the_screen_s() -> None:
    fixture = off_loop(ops_fixture)
    screen = _create(fixture, arms=_arms(fixture))
    _, second = _run_of_each_arm(fixture)

    rescreen = _create(
        fixture,
        aspects_from=(screen.id,),
        arms=[{"label": "tightened overlay", "from_run_ids": [second], "reference": True}],
    )
    kept = _create(fixture, aspects_from=(screen.id,))

    assert [arm.label for arm in rescreen.arms if arm.reference] == ["tightened overlay"]
    assert kept.reference is not None and kept.reference.label == "baseline", "naming none keeps the screen's"


# --- one baseline word per kind -------------------------------------------------------------------------------------


def test_a_control_on_an_exploratory_campaign_is_refused_saying_to_mark_a_reference() -> None:
    fixture = off_loop(ops_fixture)
    arms = _arms(fixture, reference=None)
    arms[0]["role"] = "control"

    with pytest.raises(ValidationFailedError) as at_create:
        _create(fixture, arms=arms)
    created = _create(fixture)
    with pytest.raises(ValidationFailedError) as at_update:
        _update(fixture, created.id, {"arms": arms})

    for refused in (at_create.value, at_update.value):
        assert "has no control" in str(refused) and "reference: true" in refused.remedy, refused


def test_a_reference_on_a_declared_campaign_is_refused_saying_to_name_a_control() -> None:
    fixture = off_loop(ops_fixture)

    with pytest.raises(ValidationFailedError) as refused:
        _create(fixture, exploratory=False, arms=_arms(fixture))

    assert "declares a design" in str(refused.value) and "role control" in refused.value.remedy


def test_arms_on_a_declared_campaign_s_update_are_refused() -> None:
    fixture = off_loop(ops_fixture)
    declared = _create(fixture, exploratory=False)

    with pytest.raises(ValidationFailedError) as refused:
        _update(fixture, declared.id, {"arms": _arms(fixture, reference=None)})

    assert "named when it is created" in str(refused.value) and "control_from_run_id" in refused.value.remedy


def test_two_references_are_refused() -> None:
    fixture = off_loop(ops_fixture)
    arms = _arms(fixture)
    arms[1]["reference"] = True

    with pytest.raises(ValidationFailedError, match="2 reference arms"):
        _create(fixture, arms=arms)
