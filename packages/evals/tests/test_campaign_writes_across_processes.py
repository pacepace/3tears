"""Two processes changing one campaign keep both changes, and a write that keeps losing says so.

A lock in one process serialises nothing in another, so what keeps two processes' writes apart is the store's
conditional save: a campaign is read with its etag, written only if nothing wrote it since, and otherwise read again
and changed again. Two :class:`EvalStorage` objects over one store stand for the two processes. The other process's
write is made at the one moment that matters, between this process's read and its save (:func:`_beaten_to_it`), so each
test is one fixed interleaving and never a matter of timing.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.analysis.campaigns import (
    add_runs_to_campaign,
    remove_runs_from_campaign,
    set_campaign_control,
    update_campaign,
)
from threetears.evals.analysis.service import assemble_campaign_bundle, record_arm_disposition, record_campaign_call
from threetears.evals.kernel import EvalCampaign, EvalStorage
from threetears.evals.kernel.declaration import OverriddenBar
from threetears.evals.kernel.errors import ConflictError
from threetears.evals.run.curation import delete_run, set_campaign_archived
from threetears.evals.schema.store_port import DocumentStore
from threetears.evals.storage import DocTypeRoute, InMemoryDocumentStore, RoutedDocumentStore, SqliteDocumentStore
from packages.evals.tests.factories import (
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.ops_support import TOYHOST_SCOPE, OpsFixture, ops_fixture

SCOPE = "scope-a"
CAMPAIGN = "campaign-1"
#: What the other process writes in every test that does not say otherwise.
THEIRS = "renamed by the other process"


def _beaten_to_it(
    monkeypatch: pytest.MonkeyPatch, storage: EvalStorage, other: Callable[[], object], *, times: int | None = 1
) -> list[int]:
    """Have ``other`` write just before each of ``storage``'s next ``times`` campaign saves (None: every one).

    :return: One entry per save ``storage`` attempted, for a test that counts them.
    """
    save = storage.save_campaign
    attempts: list[int] = []

    def beaten(campaign: EvalCampaign, **condition: Any) -> None:
        attempts.append(len(attempts) + 1)
        if times is None or len(attempts) <= times:
            other()
        save(campaign, **condition)

    monkeypatch.setattr(storage, "save_campaign", beaten)
    return attempts


def _two_processes(run_ids: tuple[str, ...] = ("run-1",)) -> tuple[EvalStorage, EvalStorage]:
    """Two storages over one store that holds three runs and an exploratory campaign of ``run_ids``."""
    store = InMemoryDocumentStore()
    mine, theirs = EvalStorage(store), EvalStorage(store)
    for run_id in ("run-1", "run-2", "run-3"):
        mine.save_eval_run(make_eval_run(id=run_id, scope_id=SCOPE))
    mine.save_campaign(make_aspect_campaign(id=CAMPAIGN, scope_id=SCOPE, run_ids=run_ids, design=None))
    return mine, theirs


def _update(storage: EvalStorage, campaign_id: str, scope_id: str, **updates: Any) -> EvalCampaign:
    return update_campaign(storage, campaign_id, scope_id, updates, updated_by="op", profile=toyhost_profile())


def _stored(storage: EvalStorage, campaign_id: str = CAMPAIGN, scope_id: str = SCOPE) -> EvalCampaign:
    campaign = storage.load_campaign(campaign_id, scope_id)
    assert campaign is not None
    return campaign


def _said(caplog: pytest.LogCaptureFixture, event: str) -> list[str]:
    return [line for record in caplog.records if (line := record.getMessage()).startswith(event)]


# --- both writes survive ------------------------------------------------------------------------------------------------


def _one_memory_store(_: Path) -> tuple[DocumentStore, DocumentStore]:
    store = InMemoryDocumentStore()
    return store, store


def _two_connections_to_one_file(folder: Path) -> tuple[DocumentStore, DocumentStore]:
    return SqliteDocumentStore(folder / "evals.sqlite"), SqliteDocumentStore(folder / "evals.sqlite")


def _two_routers_over_the_same_stores(_: Path) -> tuple[DocumentStore, DocumentStore]:
    route = DocTypeRoute(
        by="lifecycle",
        to={"kept": "evidence", "durable": "evidence", "regenerable": "scratch"},
        unregistered="evidence",
    )
    stores = {"evidence": InMemoryDocumentStore(), "scratch": InMemoryDocumentStore()}
    RoutedDocumentStore.relocate(stores, route, scope_ids=[], routing_scope="routing")
    return (
        RoutedDocumentStore(stores, route, routing_scope="routing"),
        RoutedDocumentStore(stores, route, routing_scope="routing"),
    )


@pytest.mark.parametrize("opened", [_one_memory_store, _two_connections_to_one_file, _two_routers_over_the_same_stores])
def test_two_processes_each_recording_an_arm_s_disposition_keep_both(
    opened: Callable[[Path], tuple[DocumentStore, DocumentStore]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    my_store, their_store = opened(tmp_path)
    fixture = ops_fixture(store=my_store)
    mine = fixture.host.eval_host
    theirs = replace(mine, storage=EvalStorage(their_store))
    campaign_id = fixture.campaign.id
    first, second = (arm.label for arm in assemble_campaign_bundle(mine, campaign_id, TOYHOST_SCOPE).arms)

    def dispose(host: Any, arm: str, reason: str) -> None:
        record_arm_disposition(
            host, campaign_id, TOYHOST_SCOPE, arm=arm, disposition="stopped", reason=reason, decided_by="op"
        )

    _beaten_to_it(monkeypatch, mine.storage, lambda: dispose(theirs, second, "Theirs."))
    with caplog.at_level(logging.INFO):
        dispose(mine, first, "Mine.")

    held = {each.arm: each.reason for each in _stored(mine.storage, campaign_id, TOYHOST_SCOPE).dispositions}
    assert held == {first: "Mine.", second: "Theirs."}
    assert len(_said(caplog, "eval.record_arm_disposition")) == 2, "each recording is logged once, retried or not"


def _adds_a_run(storage: EvalStorage) -> None:
    add_runs_to_campaign(storage, CAMPAIGN, SCOPE, ["run-2"], profile=toyhost_profile())
    assert _stored(storage).run_ids == ["run-1", "run-2"]
    assert [change.run_id for change in _stored(storage).aspects[0].membership] == ["run-2"], "joined once"


def _removes_a_run(storage: EvalStorage) -> None:
    remove_runs_from_campaign(storage, CAMPAIGN, SCOPE, ["run-1"])
    assert _stored(storage).run_ids == []
    assert [change.run_id for change in _stored(storage).aspects[0].membership] == ["run-1"], "left once"


def _describes(storage: EvalStorage) -> None:
    _update(storage, CAMPAIGN, SCOPE, description="described here")
    assert _stored(storage).description == "described here"


def _archives(storage: EvalStorage) -> None:
    assert set_campaign_archived(storage, CAMPAIGN, SCOPE, archived=True).archived
    assert _stored(storage).archived


def _deletes_a_run_it_holds(storage: EvalStorage) -> None:
    run = storage.load_eval_run("run-1", SCOPE)
    assert run is not None
    assert delete_run(storage, run, SCOPE, confirm="run-1")["campaigns_detached"] == [CAMPAIGN]
    assert _stored(storage).run_ids == []


@pytest.mark.parametrize(
    ("write", "event"),
    [
        (_adds_a_run, "eval.add_runs_to_campaign"),
        (_removes_a_run, "eval.remove_runs_from_campaign"),
        (_describes, "eval.update_campaign"),
        (_archives, "eval.set_campaign_archived"),
        (_deletes_a_run_it_holds, "eval.delete_run"),
    ],
)
def test_every_other_write_of_a_campaign_keeps_what_another_process_wrote(
    write: Callable[[EvalStorage], None], event: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mine, theirs = _two_processes()
    _beaten_to_it(
        monkeypatch,
        mine,
        lambda: theirs.save_campaign(_stored(theirs).model_copy(update={"name": THEIRS})),
    )

    with caplog.at_level(logging.INFO):
        write(mine)

    assert _stored(mine).name == THEIRS
    assert len(_said(caplog, event)) == 1, "a retried write is logged once, when it lands"


def _control(fixture: OpsFixture) -> None:
    host = fixture.host.eval_host
    run_id = fixture.campaign.run_ids[0]
    set_campaign_control(host.storage, fixture.campaign.id, TOYHOST_SCOPE, run_id, set_by="op", profile=host.profile)
    assert _stored(host.storage, fixture.campaign.id, TOYHOST_SCOPE).control is not None


def _call(fixture: OpsFixture) -> None:
    host = fixture.host.eval_host
    bundle = assemble_campaign_bundle(host, fixture.campaign.id, TOYHOST_SCOPE)
    arm = bundle.arms[0]
    recorded = record_campaign_call(
        host,
        fixture.campaign.id,
        TOYHOST_SCOPE,
        arm=arm.variant_key,
        called_by="op",
        reason="Good enough.",
        bars_overridden=[
            OverriddenBar(aspect=bar.aspect, measure=bar.measure)
            for bar in bundle.readings.missed_bars()
            if bar.arm == arm.variant_key
        ],
    )
    assert recorded.call is not None and recorded.call.reason == "Good enough."
    assert _stored(host.storage, fixture.campaign.id, TOYHOST_SCOPE) == recorded


@pytest.mark.parametrize("write", [_control, _call])
def test_a_control_and_a_call_keep_what_another_process_wrote(
    write: Callable[[OpsFixture], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryDocumentStore()
    fixture = ops_fixture(store=store)
    theirs = EvalStorage(store)
    campaign_id = fixture.campaign.id
    _beaten_to_it(
        monkeypatch,
        fixture.host.eval_host.storage,
        lambda: _update(theirs, campaign_id, TOYHOST_SCOPE, name=THEIRS),
    )

    write(fixture)

    assert _stored(theirs, campaign_id, TOYHOST_SCOPE).name == THEIRS


# --- a retried write is judged against the campaign it lands on ---------------------------------------------------------


def test_a_disposition_is_refused_when_the_other_process_changed_what_it_was_read_against(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryDocumentStore()
    fixture = ops_fixture(store=store)
    host, theirs, campaign_id = fixture.host.eval_host, EvalStorage(store), fixture.campaign.id
    arm = assemble_campaign_bundle(host, campaign_id, TOYHOST_SCOPE).arms[0].label
    attempts = _beaten_to_it(
        monkeypatch,
        host.storage,
        lambda: remove_runs_from_campaign(theirs, campaign_id, TOYHOST_SCOPE, [fixture.campaign.run_ids[-1]]),
    )

    with pytest.raises(ConflictError, match="the disposition was read against another campaign"):
        record_arm_disposition(
            host, campaign_id, TOYHOST_SCOPE, arm=arm, disposition="stopped", reason="Behind.", decided_by="op"
        )

    assert attempts == [1], "a refusal is an answer, never a lost write to try again"
    assert _stored(theirs, campaign_id, TOYHOST_SCOPE).dispositions == []


def test_a_question_reworded_as_the_other_process_adds_the_first_run_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, theirs = _two_processes(run_ids=())
    asked = minimal_aspect_design(merit_axes=[])
    mine.save_campaign(make_aspect_campaign(id=CAMPAIGN, scope_id=SCOPE, question="Is it better?", design=asked))
    _beaten_to_it(
        monkeypatch, mine, lambda: add_runs_to_campaign(theirs, CAMPAIGN, SCOPE, ["run-1"], profile=toyhost_profile())
    )

    with pytest.raises(ConflictError, match="what it declared is frozen"):
        _update(mine, CAMPAIGN, SCOPE, question="Is it cheaper?")

    stored = _stored(mine)
    assert (stored.question, stored.run_ids) == ("Is it better?", ["run-1"])


def test_a_departure_whose_first_result_cannot_be_dated_is_said_once_however_often_it_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mine, theirs = _two_processes()
    mine.save_eval_result(make_eval_result(id="r-1", eval_run_id="run-1", scope_id=SCOPE, scored_at="undated"))
    _beaten_to_it(monkeypatch, mine, lambda: _update(theirs, CAMPAIGN, SCOPE, name=THEIRS), times=2)

    with caplog.at_level(logging.INFO):
        remove_runs_from_campaign(mine, CAMPAIGN, SCOPE, ["run-1"])

    assert len(_said(caplog, "eval.membership_departure")) == 1


# --- giving up ----------------------------------------------------------------------------------------------------------


def test_a_write_that_loses_every_time_raises_a_conflict_naming_the_campaign(monkeypatch: pytest.MonkeyPatch) -> None:
    mine, theirs = _two_processes()
    attempts = _beaten_to_it(monkeypatch, mine, lambda: _update(theirs, CAMPAIGN, SCOPE, name=THEIRS), times=None)

    with pytest.raises(ConflictError, match=f"campaign '{CAMPAIGN}'.*nothing was written") as refused:
        _update(mine, CAMPAIGN, SCOPE, description="described here")

    assert 1 < len(attempts) < 20, "it tried again, and it stopped"
    assert refused.value.remedy
    stored = _stored(mine)
    assert (stored.name, stored.description) == (THEIRS, ""), "the other process's write stands"


def test_a_run_delete_that_cannot_detach_a_campaign_says_how_far_it_got(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    mine, theirs = _two_processes()
    mine.save_eval_result(make_eval_result(id="r-1", eval_run_id="run-1", scope_id=SCOPE))
    _beaten_to_it(monkeypatch, mine, lambda: _update(theirs, CAMPAIGN, SCOPE, name=THEIRS), times=None)
    run = mine.load_eval_run("run-1", SCOPE)
    assert run is not None

    with pytest.raises(ConflictError, match=f"PARTIALLY DELETED: 1 result.*campaign '{CAMPAIGN}'") as refused:
        delete_run(mine, run, SCOPE, confirm="run-1")

    assert "delete" in refused.value.remedy
    assert mine.load_eval_run("run-1", SCOPE) is not None, "the run is kept, so the delete can be finished"
    assert len(_said(caplog, "eval.delete_run PARTIAL")) == 1


def test_a_campaign_gone_since_the_delete_listed_it_holds_nothing_to_detach(monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemoryDocumentStore()
    mine = EvalStorage(store)
    mine.save_eval_run(make_eval_run(id="run-1", scope_id=SCOPE))
    mine.save_campaign(make_aspect_campaign(id=CAMPAIGN, scope_id=SCOPE, run_ids=["run-1"]))
    listed = mine.list_campaigns

    def then_gone(scope_id: str) -> list[EvalCampaign]:
        campaigns = listed(scope_id)
        store.delete(CAMPAIGN, scope_id)
        return campaigns

    monkeypatch.setattr(mine, "list_campaigns", then_gone)
    run = mine.load_eval_run("run-1", SCOPE)
    assert run is not None

    assert delete_run(mine, run, SCOPE, confirm="run-1")["campaigns_detached"] == []
    assert mine.load_campaign(CAMPAIGN, SCOPE) is None, "the delete did not write the campaign back"
