"""A campaign with no control, built from runs a test's arms ran: what a reader is told of arms no test compared.

:func:`no_control_bundle` assembles it through the toy host, as ``run_facts_support`` does a campaign with a control.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from packages.evals.tests.campaign_support import ASKED_AT
from packages.evals.tests.factories import fixture_variant_key, make_aspect_campaign, make_eval_run
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.kind import FIELD_COUNT_ERROR
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.run_facts_support import ASPECT, CHECK, RAN_AT, result_of
from threetears.evals.analysis import assemble_context_bundle
from threetears.evals.analysis.campaign_bundle import CampaignBundle, build_campaign_bundle
from threetears.evals.analysis.campaign_readings import campaign_readings
from threetears.evals.kernel.declaration import CampaignArm
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.schema.models import GoalStateOutcome, RoleUsage

__all__ = ["DEAR", "FIRST", "LIKE", "no_control_bundle"]

#: The three arms: the reference passes every case, the second half of them at twice the cost, the third all of them.
FIRST, DEAR, LIKE = "first", "dear", "like"


def no_control_bundle(
    arms: tuple[str, ...] = (FIRST, DEAR, LIKE),
    *,
    reference: bool = True,
    cases: int = 12,
    repeats: Mapping[str, int] | None = None,
) -> CampaignBundle:
    """An exploratory campaign of the arms over one aspect; ``dear`` fails its even cases and costs twice as much. An arm
    runs each case once, or as often as ``repeats`` says."""
    runs = [
        make_eval_run(
            id=f"run-{arm}",
            status="completed",
            candidate_model=arm,
            test_case_ids=[f"tc-{index}" for index in range(cases)],
            created_at=RAN_AT,
        )
        for arm in arms
    ]

    def result(run: Any, index: int, repeat: int) -> Any:
        dear = run.candidate_model == DEAR
        spent = (0.04 + index * 0.0002) if dear else 0.02 + index * 0.0001
        return result_of(
            run,
            index,
            id=f"{run.id}-{index}-{repeat}",
            k_iteration=repeat,
            usage=[RoleUsage(role="candidate", model=run.candidate_model, cost_usd=spent, call_count=1)],
            goal_state_outcomes=[GoalStateOutcome(expression=CHECK, passed=not (dear and index % 2 == 0))],
            host_measures={FIELD_COUNT_ERROR: 3.0 if dear else 1.0},
        )

    listed = [
        CampaignArm(
            identity_version=IDENTITY_VERSION,
            label=arm,
            role="candidate",
            variant_key=fixture_variant_key(arm),
            reference=reference and place == 0,
        )
        for place, arm in enumerate(arms)
    ]
    campaign = make_aspect_campaign(
        id="campaign-no-control",
        label=ASPECT,
        run_ids=[run.id for run in runs],
        design=None,
        arms=listed,
        scope_id=runs[0].scope_id,
        name="no control",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
        created_at=ASKED_AT,
    )
    results = {
        run.id: [
            result(run, index, repeat)
            for index in range(cases)
            for repeat in range(1, (repeats or {}).get(run.candidate_model, 1) + 1)
        ]
        for run in runs
    }
    bundle = assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=toyhost_profile())
    readings = campaign_readings(campaign, {ASPECT: bundle}, arms=listed)
    return build_campaign_bundle(campaign, [bundle], arms=listed, readings=readings)
