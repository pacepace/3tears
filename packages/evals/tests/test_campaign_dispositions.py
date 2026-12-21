"""What was decided about each arm of a campaign: advanced, not advanced or stopped, and its evidence flag (#1437).

A screen ends with a decision about each arm, not one winner, and a wrong stop is caught only if the stop's evidence is
recorded beside it. Pinned here:

- **A disposition on one arm** stores who decided, why and the evidence it was read against, keeps every arm in every
  reading, and is printed beside every arm on the campaign's page and on the report input's first screen. It works
  on an exploratory campaign and on a declared one.
- **Per arm**: a new disposition on an arm replaces that arm's earlier one and leaves every other arm's.
- **The evidence flag**: a run joining after the decision, or the evidence's fingerprint moving (a stored result
  changed), flags the decision on the page and on the first screen.
- **Refused**: an arm the campaign does not have, a blank reason, and a person's disposition the host does not attest;
  nothing is written.
- **The call carries its evidence too**: a recorded call stores the bundle's fingerprint, which nothing wrote before,
  so its read says whether the evidence moved instead of saying nothing; and the call's arm reads as adopted (kept,
  for the control) in the decisions table where the call is the later decision.

The toy host's campaign runs two arms, one run each, so "every arm stays" is shown with one arm decided and the other
not; nothing in the rule counts arms.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.actions import MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis.report.blocks import TableBlock
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.service import assemble_campaign_bundle, campaign_report
from threetears.evals.analysis.style import printed_arm_labels
from threetears.evals.kernel import ArmDisposition, EvalCampaign
from threetears.evals.kernel.errors import ConflictError, ValidationFailedError
from threetears.evals.ops.analysis import CampaignChanges, campaign_disposition, campaign_update
from threetears.evals.ops.host import OpsHost
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, OpsFixture, ops_fixture

MODEL = "anthropic/claude-opus"
PERSON = "ana@example.com"
#: The toy candidate misses its field-accuracy bar, which a call on it overrides by name.
MISSED_BAR = "extract_invoice_fields/field_accuracy"


def _attests(*, scope_id: str, caller: str, person: str, operation: str) -> str | None:
    """The host's check: it vouches for :data:`CALLER` relaying anyone through ``campaign_disposition``."""
    return person.lower() if (caller, operation) == (CALLER.identity, "campaign_disposition") else None


def _host(fixture: OpsFixture, attests: Any = None) -> OpsHost:
    launch = fixture.host.launch
    return replace(fixture.host, launch=replace(launch, eval_host=replace(launch.eval_host, attests_person=attests)))


def _evals() -> MountedTool:
    return {tool.name: tool for tool in eval_catalogue().mount_all(standard_tools())}["evals"]


async def _act(host: OpsHost, action: str, **params: Any) -> Any:
    return await _evals().call({"action": action, **params}, host=host, caller=CALLER)


async def _dispose(host: OpsHost, campaign_id: str, arm: str, disposition: str, **params: Any) -> Any:
    given = {"made_by": "model", "call_model": MODEL, "disposition_reason": "Behind on accuracy; no more spend."}
    params = {key: value for key, value in (given | params).items() if value is not None}
    return await _act(host, "campaign_disposition", campaign_id=campaign_id, arm=arm, disposition=disposition, **params)


def _stored(host: OpsHost, campaign_id: str) -> EvalCampaign:
    campaign = off_loop(host.eval_host.storage.load_campaign, campaign_id, TOYHOST_SCOPE)
    assert campaign is not None
    return campaign


def _arm_labels(host: OpsHost, campaign_id: str) -> list[str]:
    bundle = off_loop(assemble_campaign_bundle, host.eval_host, campaign_id, TOYHOST_SCOPE)
    return [arm.label for arm in bundle.arms]


def _decisions(host: OpsHost, campaign_id: str) -> dict[str, dict[str, Any]]:
    """The page's decisions table, row by row, by arm."""
    page = off_loop(campaign_report, host.eval_host, campaign_id, TOYHOST_SCOPE)
    tables = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "decisions"]
    assert len(tables) == 1, "the page holds one decisions table once a disposition is recorded"
    rows = tables[0].rows
    return {
        str(row["arm"].value): {key: cell.value for key, cell in row.items()} | {"flag": row["since"].flag}
        for row in rows
    }


def _first_screen(host: OpsHost, campaign_id: str) -> Any:
    bundle = off_loop(assemble_campaign_bundle, host.eval_host, campaign_id, TOYHOST_SCOPE)
    screen = report_input(bundle).first_screen
    assert screen is not None
    return screen


def _declared(fixture: OpsFixture) -> None:
    """The toy campaign with its first run's arm named the control, so it is a declared comparison."""
    off_loop(
        campaign_update,
        fixture.host.eval_host,
        fixture.campaign.id,
        CampaignChanges(control_from_run_id=fixture.campaign.run_ids[0]),
        TOYHOST_SCOPE,
        updated_by=CALLER.identity,
    )


# --- one arm decided, every arm kept --------------------------------------------------------------------------------


@pytest.mark.parametrize("declared", [False, True], ids=["exploratory", "declared"])
async def test_not_advancing_one_arm_keeps_every_arm_and_marks_that_one(declared: bool) -> None:
    fixture = off_loop(ops_fixture)
    if declared:
        _declared(fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    before = _arm_labels(host, campaign_id)
    decided, other = before[-1], before[0]

    outcome = await _dispose(host, campaign_id, decided, "not_advanced", on_behalf_of=PERSON)

    assert not outcome.is_error, outcome.text
    line = outcome.structured["disposition"]
    assert (line["disposition"], line["made_by"], line["model"], line["on_behalf_of"]) == (
        "not_advanced",
        "model",
        MODEL,
        PERSON,
    )
    assert line["decided_by"] == CALLER.identity
    assert _arm_labels(host, campaign_id) == before, "a disposition removes no arm"
    rows = _decisions(host, campaign_id)
    assert set(rows) == set(before), "every arm has a row, decided or not"
    assert rows[decided]["decision"] == "Not advanced"
    assert rows[decided]["by"] == f"{MODEL}, for {PERSON}"
    assert rows[decided]["reason"] == "Behind on accuracy; no more spend."
    assert (rows[decided]["since"], rows[decided]["flag"]) == ("nothing", None)
    assert rows[other]["decision"] == "No decision"
    (read,) = _first_screen(host, campaign_id).dispositions
    assert (read.arm, read.disposition, read.runs_joined_since, read.identity_changed) == (
        decided,
        "not_advanced",
        0,
        False,
    )


async def test_a_page_with_no_disposition_has_no_decisions_table() -> None:
    fixture = off_loop(ops_fixture)
    page = off_loop(campaign_report, fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE)

    assert [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "decisions"] == []
    assert _first_screen(fixture.host, fixture.campaign.id).dispositions == []


async def test_a_new_disposition_replaces_its_arm_s_earlier_one_and_leaves_the_others() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    first, second = _arm_labels(host, campaign_id)

    await _dispose(host, campaign_id, first, "advanced")
    await _dispose(host, campaign_id, second, "stopped", disposition_reason="Leaked a field in 3 of 40 cases.")
    await _dispose(host, campaign_id, first, "not_advanced")

    held = {each.arm: each.disposition for each in _stored(host, campaign_id).dispositions}
    assert held == {first: "not_advanced", second: "stopped"}
    rows = _decisions(host, campaign_id)
    assert (rows[first]["decision"], rows[second]["decision"]) == ("Not advanced", "Stopped")


# --- the evidence flag ----------------------------------------------------------------------------------------------


async def test_a_run_joining_after_the_decision_flags_it() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    arm = _arm_labels(host, campaign_id)[0]
    await _dispose(host, campaign_id, arm, "stopped")
    # As it would read had the campaign's last run joined after the decision: the decision holds the runs before it.
    stored = _stored(host, campaign_id)
    (disposition,) = stored.dispositions
    earlier = disposition.model_copy(update={"run_ids": stored.run_ids[:-1]})
    off_loop(host.eval_host.storage.save_campaign, stored.model_copy(update={"dispositions": [earlier]}))

    row = _decisions(host, campaign_id)[arm]

    assert (row["since"], row["flag"]) == ("1 run joined", "evidence moved since")
    (read,) = _first_screen(host, campaign_id).dispositions
    assert read.runs_joined_since == 1


async def test_evidence_that_moved_after_the_decision_flags_it() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    arm = _arm_labels(host, campaign_id)[0]
    await _dispose(host, campaign_id, arm, "stopped")
    recorded = _stored(host, campaign_id).dispositions[0].evidence_fingerprint
    # A re-measure: one stored result of the campaign changes what it records.
    storage = host.eval_host.storage
    (result, *_) = off_loop(storage.query_eval_results_by_run, fixture.campaign.run_ids[0], TOYHOST_SCOPE)
    off_loop(storage.save_eval_result, result.model_copy(update={"turns_delivered": (result.turns_delivered or 0) + 1}))
    moved = off_loop(assemble_campaign_bundle, host.eval_host, campaign_id, TOYHOST_SCOPE).fingerprint()
    assert moved != recorded, "the change must move the evidence's fingerprint, or this test proves nothing"

    row = _decisions(host, campaign_id)[arm]

    assert (row["since"], row["flag"]) == ("the evidence changed", "evidence moved since")
    (read,) = _first_screen(host, campaign_id).dispositions
    assert (read.runs_joined_since, read.identity_changed) == (0, True)


# --- refused --------------------------------------------------------------------------------------------------------


async def test_an_arm_the_campaign_does_not_have_is_refused_and_nothing_is_written() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)

    outcome = await _dispose(host, fixture.campaign.id, "nobody", "stopped")

    assert outcome.is_error and "has no arm 'nobody'" in outcome.text, outcome.text

    assert _stored(host, fixture.campaign.id).dispositions == []


async def test_a_blank_reason_is_refused_where_a_host_records_one_itself() -> None:
    """The action's schema refuses a blank reason; a host calling the operation is held to it by the record, which
    strips whitespace as the schema does."""
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    arm = _arm_labels(host, fixture.campaign.id)[0]

    with pytest.raises(ValidationFailedError, match=r"(?s)reason.*at least 1 character"):
        off_loop(
            campaign_disposition,
            host.eval_host,
            fixture.campaign.id,
            TOYHOST_SCOPE,
            arm=arm,
            disposition="stopped",
            reason="   ",
            decided_by=CALLER.identity,
        )

    assert _stored(host, fixture.campaign.id).dispositions == []


async def test_a_person_s_disposition_is_recorded_only_when_the_host_attests_it() -> None:
    fixture = off_loop(ops_fixture)
    campaign_id = fixture.campaign.id
    arm = _arm_labels(fixture.host, campaign_id)[0]
    person = {"made_by": "person", "person": "Ana@Example.com", "call_model": None}

    unattested = await _dispose(_host(fixture), campaign_id, arm, "advanced", **person)
    assert unattested.is_error and unattested.refusal is not None
    assert (unattested.refusal.kind, unattested.refusal.status) == ("refused", 403)
    assert _stored(fixture.host, campaign_id).dispositions == []

    attested = await _dispose(_host(fixture, _attests), campaign_id, arm, "advanced", **person)

    assert not attested.is_error, attested.text
    line = attested.structured["disposition"]
    assert (line["made_by"], line["decided_by"]) == ("person", PERSON)


# --- the call carries its evidence, and reads in the table ----------------------------------------------------------


async def test_a_recorded_call_carries_the_evidence_it_was_read_against() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    arm = _arm_labels(host, campaign_id)[0]

    await _act(host, "campaign_record", campaign_id=campaign_id, arm=arm, bars_overridden=[MISSED_BAR])

    call = _stored(host, campaign_id).call
    assert call is not None
    bundle = off_loop(assemble_campaign_bundle, host.eval_host, campaign_id, TOYHOST_SCOPE)
    assert call.evidence_fingerprint == bundle.fingerprint()
    read = _first_screen(host, campaign_id).call
    assert read is not None and read.identity_changed is False


async def test_the_called_arm_reads_as_adopted_where_the_call_is_the_later_decision() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    first, second = _arm_labels(host, campaign_id)
    await _dispose(host, campaign_id, first, "advanced")
    await _dispose(host, campaign_id, second, "not_advanced")

    await _act(host, "campaign_record", campaign_id=campaign_id, arm=first, bars_overridden=[MISSED_BAR])

    rows = _decisions(host, campaign_id)
    assert (rows[first]["decision"], rows[second]["decision"]) == ("Adopted", "Not advanced")

    await _dispose(host, campaign_id, first, "stopped")

    assert _decisions(host, campaign_id)[first]["decision"] == "Stopped", "the later decision on an arm is its row's"


async def test_the_control_the_call_keeps_reads_as_kept() -> None:
    fixture = off_loop(ops_fixture)
    _declared(fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    control, candidate = _arm_labels(host, campaign_id)
    await _dispose(host, campaign_id, candidate, "not_advanced")

    await _act(host, "campaign_record", campaign_id=campaign_id, arm=control, bars_overridden=[MISSED_BAR])

    rows = _decisions(host, campaign_id)
    assert (rows[control]["decision"], rows[candidate]["decision"]) == ("Kept", "Not advanced")


async def test_a_decided_arm_whose_runs_left_keeps_its_row() -> None:
    """A disposition outlives its arm's runs leaving the campaign: the decision is still said, by the label it was
    recorded under and flagged (its evidence moved), never dropped with the arm."""
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    left = _arm_labels(host, campaign_id)[-1]
    await _dispose(host, campaign_id, left, "stopped")
    stored = _stored(host, campaign_id)
    (gone,) = [
        run_id
        for run_id in stored.run_ids
        if any(
            result.variant_key == stored.dispositions[0].variant_key
            for result in off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
        )
    ]

    await _act(host, "campaign_runs_remove", campaign_id=campaign_id, run_ids=[gone])

    (remaining,) = _arm_labels(host, campaign_id)
    assert remaining != left, "the arm's one run left, so the readings no longer name it"
    rows = _decisions(host, campaign_id)
    assert set(rows) == {left, remaining}
    assert (rows[left]["decision"], rows[left]["flag"]) == ("Stopped", "evidence moved since")
    assert rows[remaining]["decision"] == "No decision"
    (read,) = _first_screen(host, campaign_id).dispositions
    assert read.arm == left, "the first screen names the departed arm by its recorded label, as the page does"


async def test_a_called_arm_whose_runs_left_is_named_by_its_recorded_label() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    called = _arm_labels(host, campaign_id)[0]
    await _act(host, "campaign_record", campaign_id=campaign_id, arm=called, bars_overridden=[MISSED_BAR])
    stored = _stored(host, campaign_id)
    assert stored.call is not None
    (gone,) = [
        run_id
        for run_id in stored.run_ids
        if any(
            result.variant_key == stored.call.variant_key
            for result in off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
        )
    ]

    await _act(host, "campaign_runs_remove", campaign_id=campaign_id, run_ids=[gone])

    read = _first_screen(host, campaign_id).call
    assert read is not None and read.arm == called


def test_a_campaign_changed_while_its_readings_were_read_refuses_the_disposition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second read, under the write lock, finds the question changed since the first: the disposition was read
    against another campaign, so it is refused and nothing is written."""
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    arm = _arm_labels(host, campaign_id)[0]
    storage = host.eval_host.storage
    read = storage.load_campaign
    reads: list[str] = []

    def changing(wanted: str, scope_id: str) -> EvalCampaign | None:
        reads.append(wanted)
        found = read(wanted, scope_id)
        return found if found is None or len(reads) == 1 else found.model_copy(update={"question": "Another?"})

    monkeypatch.setattr(storage, "load_campaign", changing)
    with pytest.raises(ConflictError, match="the disposition was read against another campaign"):
        off_loop(
            campaign_disposition,
            host.eval_host,
            campaign_id,
            TOYHOST_SCOPE,
            arm=arm,
            disposition="stopped",
            reason="Leaked a field.",
            decided_by=CALLER.identity,
        )
    monkeypatch.undo()
    assert _stored(host, campaign_id).dispositions == []


def test_a_stored_campaign_holding_two_dispositions_on_one_arm_is_refused() -> None:
    """The service replaces an arm's disposition, so two only arrive in a document written another way: refused on
    read, since two decisions on one arm would disagree."""
    fixture = off_loop(ops_fixture)
    held = ArmDisposition(
        arm="a",
        variant_key="0" * 64,
        disposition="stopped",
        reason="Leaked a field.",
        evidence_fingerprint="v3:" + "0" * 64,
        decided_by=CALLER.identity,
    )
    document = fixture.campaign.model_dump(mode="json") | {"dispositions": [held.model_dump(mode="json")] * 2}

    with pytest.raises(ValueError, match="carry more than one disposition"):
        EvalCampaign.model_validate(document)


# --- an arm named from the page; the reply is the arm's own ---------------------------------------------------------


async def test_an_arm_is_named_by_the_label_its_page_prints_and_a_refusal_lists_what_is_accepted() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    bundle = off_loop(assemble_campaign_bundle, host.eval_host, campaign_id, TOYHOST_SCOPE)
    arm = bundle.arms[0]
    printed = printed_arm_labels(bundle)[arm.variant_key]

    refused = await _dispose(host, campaign_id, "nobody", "stopped")
    assert refused.is_error
    assert f"{printed!r} = {arm.variant_key}" in refused.text, refused.text

    done = await _dispose(host, campaign_id, printed, "advanced")
    assert not done.is_error, done.text
    assert [each.variant_key for each in _stored(host, campaign_id).dispositions] == [arm.variant_key]


async def test_the_reply_is_the_disposition_recorded_for_the_arm_not_the_last_one_held() -> None:
    fixture = off_loop(ops_fixture)
    host = _host(fixture)
    campaign_id = fixture.campaign.id
    first, second = _arm_labels(host, campaign_id)
    await _dispose(host, campaign_id, second, "stopped", disposition_reason="Other arm, held last.")
    stored = _stored(host, campaign_id)
    # Another writer's record of the second arm lands after ours: a reply taken by position would name it.
    real = host.eval_host.storage.load_campaign

    def late(campaign_id_: str, scope_id: str) -> EvalCampaign | None:
        campaign = real(campaign_id_, scope_id)
        if campaign is None or len(campaign.dispositions) != 2:
            return campaign
        return campaign.model_copy(update={"dispositions": list(reversed(campaign.dispositions))})

    host.eval_host.storage.load_campaign = late  # type: ignore[method-assign]
    outcome = await _dispose(host, campaign_id, first, "advanced")
    assert not outcome.is_error, outcome.text
    assert first in outcome.text and "advanced" in outcome.text, outcome.text
    assert stored.dispositions[0].arm == second
