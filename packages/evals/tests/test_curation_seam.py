"""The curation family answers without an ``EvalService`` — the property that makes it a seam.

The host's own suite owns the behaviour: what archive protects, what delete cascades to,
what a partial failure reports. It exercises all of it through the host's service, which is
right — that is how a host's REST and MCP surfaces reach these functions.

This file pins something the behaviour suite structurally cannot: that
:mod:`threetears.evals.run.curation` is reachable *without* constructing a service, over
nothing but a storage double. That is the difference between an extraction and a
file split, and it is invisible to every test that goes through the service —
which would keep passing if the family were folded straight back into the class.
Without a test that never mentions ``EvalService``, "the family is exercisable on
its own" is a claim about the code's shape rather than a demonstrated property.

Detaching a run from a campaign is the campaign family's
(:func:`threetears.evals.analysis.campaigns.remove_runs_from_campaign`), and its seam is pinned here
beside the delete cascade's own detach, because the two edit the same membership under the same lock.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel
from threetears.evals.analysis import campaigns
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import CampaignArm
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.errors import NotFoundError, StorageError, ValidationFailedError
from threetears.evals.kernel.run_pages import ResultKey
from threetears.evals.kernel.storage import EvalStorage
from threetears.evals.run import curation

from packages.evals.tests.factories import make_aspect_campaign
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile

SCOPE = "uni-1"


def _controlled(run_ids: list[str], key: str, **overrides: Any) -> EvalCampaign:
    """A campaign of one aspect holding ``run_ids``, its control the typed key ``key``."""
    control = CampaignArm(label="control", role="control", variant_key=key, identity_version=IDENTITY_VERSION)
    return make_aspect_campaign(run_ids=run_ids, control=control, **overrides)


def _storage_double() -> MagicMock:
    """A storage stand-in that succeeds at everything.

    ``spec=EvalStorage`` so a call to a method storage does not have fails here
    rather than passing silently against a permissive mock.
    """
    storage = MagicMock(spec=EvalStorage)
    storage.query_eval_result_ids_by_run.return_value = []
    storage.query_eval_result_keys_by_run.return_value = []
    storage.list_campaigns.return_value = []
    # A run that left reads as gone: its departure records no first result, as a deleted run's does.
    storage.load_eval_run.return_value = None
    storage.delete_eval_result.return_value = True
    storage.delete_eval_run.return_value = True
    storage.delete_analysis.return_value = True
    storage.delete_insight.return_value = True
    storage.save_campaign.return_value = True
    return storage


def _keys(*ids: str) -> list[ResultKey]:
    """What a store answers for a run holding these results."""
    return [ResultKey(one, "case-1", 1, "model", "2026-07-01T00:00:00Z") for one in ids]


def _run(run_id: str = "doomed", *, status: str = "completed") -> Any:
    """A run stand-in carrying only what the delete path reads."""
    run = MagicMock()
    run.id = run_id
    run.status = status
    run.launch_group_id = None
    run.completeness = None
    return run


# ---------------------------------------------------------------------------
# The confirmation contract — a pure function, no storage of any kind
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("confirm", [None, "", "yes", "DOOMED", "doome"])
def test_confirmation_refuses_anything_that_is_not_the_id(confirm: str | None) -> None:
    with pytest.raises(ValidationFailedError) as excinfo:
        curation.require_delete_confirmation("run", "doomed", confirm)
    # The refusal names the id to echo, so the caller can act on it without
    # going and reading the source of the check.
    assert "confirm='doomed'" in excinfo.value.remedy


def test_confirmation_accepts_the_echoed_id_ignoring_surrounding_whitespace() -> None:
    curation.require_delete_confirmation("run", "doomed", "  doomed  ")


def test_confirmation_defaults_to_offering_the_archive_alternative() -> None:
    """The default is what every archivable eval object should keep saying."""
    with pytest.raises(ValidationFailedError) as excinfo:
        curation.require_delete_confirmation("run", "doomed", None)
    assert "archive it instead to exclude it from cohorts without destroying it" in excinfo.value.remedy


def test_confirmation_names_the_cascade_when_one_is_supplied() -> None:
    """A caller told only the id is weighing the wrong object."""
    with pytest.raises(ValidationFailedError) as excinfo:
        curation.require_delete_confirmation("case", "doomed", None, cascade="and its 4 stored eval results")
    assert "deleting case 'doomed' and its 4 stored eval results is unrecoverable" in str(excinfo.value.message)


def test_the_archivable_set_named_by_the_default_alternative_matches_the_models() -> None:
    """The default refusal says "archive it instead"; these are the objects that can.

    A canary rather than a comment, because a comment naming a set goes stale the first
    time the set changes — and this one had. It claimed the property was "true of runs,
    results, analyses and insights", which was wrong about two of the four, and that
    wrongness reached the live refusal text for both: a caller refused a result delete or
    an insight delete was told to archive an object with no ``archived`` field and no
    writer for one.

    If a model here gains or loses ``archived``, this fails — and the fix is to move it
    between the two groups AND revisit whichever ``delete_*`` sends its callers to the
    default alternative.
    """
    from threetears.evals.kernel.campaign import EvalAnalysis, EvalCampaign, EvalInsight
    from threetears.evals.schema.models import EvalResult, EvalRun

    archivable: set[type[BaseModel]] = {EvalRun, EvalAnalysis, EvalCampaign}
    not_archivable: set[type[BaseModel]] = {EvalResult, EvalInsight}

    assert all("archived" in model.model_fields for model in archivable)
    assert not any("archived" in model.model_fields for model in not_archivable)


def test_a_refused_result_delete_is_pointed_at_the_run_archive_not_a_result_one() -> None:
    """There is no per-result archive; the reversible move exists one level up."""
    storage = _storage_double()
    result = MagicMock()
    result.id = "res-1"
    result.eval_run_id = "run-1"

    with pytest.raises(ValidationFailedError) as excinfo:
        curation.delete_result(storage, result, SCOPE, confirm=None)

    message = str(excinfo.value)
    assert "archive the whole run instead" in message
    assert "there is no per-result archive" in message


def test_a_refused_insight_delete_is_not_offered_an_archive_that_does_not_exist() -> None:
    """An insight has no archive, and the refusal says why rather than implying a gap.

    The ANALYSIS shown false is archived, and the insights it minted are deleted. So delete
    is the answer here, and the message must not send a caller looking for a surface that
    does not exist.
    """
    storage = _storage_double()
    storage.load_insight.return_value = MagicMock(id="ins-1")

    with pytest.raises(ValidationFailedError) as excinfo:
        curation.delete_insight(storage, "ins-1", SCOPE, confirm=None)

    message = str(excinfo.value)
    assert "an insight has no archive" in message
    assert "archive it instead to exclude it from cohorts" not in message


def test_confirmation_takes_a_replacement_alternative_for_an_unarchivable_object() -> None:
    """Pointing a refused caller at a surface the object does not have is worse than silence."""
    with pytest.raises(ValidationFailedError) as excinfo:
        curation.require_delete_confirmation("case", "doomed", None, alternative="edit it in place")
    message = str(excinfo.value)
    assert excinfo.value.remedy.endswith("or edit it in place")
    assert "archive it instead" not in message


# ---------------------------------------------------------------------------
# The family, driven with no service in sight
# ---------------------------------------------------------------------------


def test_delete_run_destroys_results_before_the_run_document() -> None:
    """Order matters: a run that outlived its results is recoverable state; results
    that outlived their run are unreadable rows that still enter every aggregate.
    """
    storage = _storage_double()
    storage.query_eval_result_keys_by_run.return_value = _keys("res-1")
    calls: list[str] = []

    def deleting(what: str) -> Callable[..., bool]:
        def delete(*_: object, **__: object) -> bool:
            calls.append(what)
            return True

        return delete

    storage.delete_eval_result.side_effect = deleting("result")
    storage.delete_eval_run.side_effect = deleting("run")

    removed = curation.delete_run(storage, _run(), SCOPE, confirm="doomed")

    assert calls == ["result", "run"]
    assert removed == {"run_id": "doomed", "results_deleted": 1, "campaigns_detached": []}


def test_delete_run_refuses_a_live_run_and_destroys_nothing() -> None:
    storage = _storage_double()

    with pytest.raises(ValidationFailedError):
        curation.delete_run(storage, _run(status="running"), SCOPE, confirm="doomed")

    storage.delete_eval_result.assert_not_called()
    storage.delete_eval_run.assert_not_called()


def test_a_failed_result_delete_leaves_the_run_document_alone() -> None:
    storage = _storage_double()
    storage.query_eval_result_keys_by_run.return_value = _keys("res-1")
    storage.delete_eval_result.return_value = False

    with pytest.raises(StorageError):
        curation.delete_run(storage, _run(), SCOPE, confirm="doomed")

    storage.delete_eval_run.assert_not_called()


def test_a_refused_result_delete_names_its_cause_and_leaves_the_run_alone() -> None:
    """#650: a result kept because its trace survived is a failed cascade, not a clean one."""
    storage = _storage_double()
    storage.query_eval_result_keys_by_run.return_value = _keys("res-kept", "res-gone")

    def _delete(result_id: str, scope_id: str) -> bool:
        if result_id == "res-kept":
            raise StorageError("result 'res-kept' left intact: its trace 'res-kept:trace' could not be deleted")
        return True

    storage.delete_eval_result.side_effect = _delete

    with pytest.raises(StorageError, match=r"1 of 2 result\(s\).*res-kept.*trace 'res-kept:trace'"):
        curation.delete_run(storage, _run(), SCOPE, confirm="doomed")

    assert storage.delete_eval_result.call_count == 2
    storage.delete_eval_run.assert_not_called()


def test_delete_insight_loads_its_own_target_and_raises_when_absent() -> None:
    """The one delete with no service read helper in front of it, so the
    not-found check lives here rather than at the call site.
    """
    storage = _storage_double()
    storage.load_insight.return_value = None

    with pytest.raises(NotFoundError):
        curation.delete_insight(storage, "nope", SCOPE, confirm="nope")

    storage.delete_insight.assert_not_called()


def test_detaching_an_unattached_run_is_refused_before_any_write() -> None:
    storage = _storage_double()
    storage.load_campaign_with_etag.return_value = (make_aspect_campaign(run_ids=["r1"]), "etag-1")

    with pytest.raises(ValidationFailedError):
        campaigns.remove_runs_from_campaign(storage, "camp-1", SCOPE, ["r1", "never-attached"])

    storage.save_campaign.assert_not_called()


def test_detaching_the_run_a_control_was_declared_from_is_no_longer_refused() -> None:
    """The guard this path used to carry is GONE, and its absence is the deliverable.

    While the control was a run id, detaching that run left the campaign pointing at a
    non-member, so the detach refused and made the operator clear the designation first. The
    declaration names a VARIANT: detaching a run cannot invalidate one, because another
    observation may carry the identical contestant stack — and where none does, the bundle
    reports the control as unobserved rather than the campaign silently reading as an
    undesignated bag of runs. That question is also only answerable where the observations
    are read, which a detach has no reason to pay for.
    """
    campaign = _controlled(["ctl", "cell"], "a" * 64)
    storage = _storage_double()
    storage.load_campaign_with_etag.return_value = (campaign, "etag-1")
    storage.save_campaign.return_value = True

    detached = campaigns.remove_runs_from_campaign(storage, "camp-1", SCOPE, ["ctl"])

    assert detached.run_ids == ["cell"]
    assert detached.control == campaign.control, "detaching a run must not edit the declaration"
    storage.save_campaign.assert_called_once_with(detached, if_match="etag-1")


def test_detaching_a_run_leaves_the_declaration_untouched() -> None:
    """Membership and the declaration are two facts, and this path writes only the first."""
    campaign = _controlled(["ctl", "cell", "stray"], "b" * 64)
    storage = _storage_double()
    storage.load_campaign_with_etag.return_value = (campaign, "etag-1")
    storage.save_campaign.return_value = True

    detached = campaigns.remove_runs_from_campaign(storage, "camp-1", SCOPE, ["stray"])

    assert detached.run_ids == ["ctl", "cell"]
    assert detached.control is not None and detached.control.variant_key == "b" * 64
    assert (detached.question, detached.floors, detached.declared_at) == (
        campaign.question,
        campaign.floors,
        campaign.declared_at,
    )


def test_deleting_a_run_detaches_membership_and_leaves_the_declared_control_alone() -> None:
    """The cascade's control-clearing branch is gone for the same reason the detach guard is.

    It existed so destroying a run could not leave a designation pointing at an id that no
    longer resolves — a dangling reference reading downstream as a control the analysis merely
    failed to load. A variant key is not a pointer at a run, so nothing dangles, and clearing
    the declaration here would DESTROY operator input on the strength of one run's deletion.
    """
    campaign = _controlled(["ctl", "cell"], "c" * 64, id="camp-1")
    storage = _storage_double()
    storage.list_campaigns.return_value = [campaign]
    storage.load_campaign_with_etag.return_value = (campaign, "etag-1")
    storage.save_campaign.return_value = True

    removed = curation.delete_run(storage, _run("ctl"), SCOPE, confirm="ctl")

    assert removed["campaigns_detached"] == ["camp-1"]
    # Only the run's own scope is scanned: a campaign holds runs of its own scope alone.
    storage.list_campaigns.assert_called_once_with(SCOPE)

    (saved,) = [call.args[0] for call in storage.save_campaign.call_args_list]
    assert saved.run_ids == ["cell"], "detached from the aspect that held it"
    assert saved.control is not None and saved.control.variant_key == "c" * 64


@pytest.mark.parametrize(("stored", "empty"), [(20, False), (None, False), (0, True)])
def test_a_deleted_run_leaves_as_one_that_held_nothing_only_where_it_recorded_storing_none(
    stored: int | None, empty: bool
) -> None:
    """A delete taken up again may find the results gone already, so that none is found is no sign the run was never read:
    its campaign then counts its looks as a lower bound."""
    campaign = _controlled(["ctl", "cell"], "c" * 64, id="camp-1")
    storage = _storage_double()
    storage.list_campaigns.return_value = [campaign]
    storage.load_campaign_with_etag.return_value = (campaign, "etag-1")
    run = _run("cell")
    run.completeness = None if stored is None else MagicMock(persisted_cells=stored)

    curation.delete_run(storage, run, SCOPE, confirm="cell")

    (saved,) = [call.args[0] for call in storage.save_campaign.call_args_list]
    (left,) = [change for change in saved.aspects[0].membership if change.run_id == "cell" and change.change == "left"]
    assert (left.first_result_at, left.empty) == (None, empty)


def test_archiving_a_run_already_in_the_target_state_writes_nothing() -> None:
    storage = _storage_double()
    current = MagicMock()
    current.archived = True
    storage.load_eval_runs.return_value = [current]

    # The run is loaded as a listing, with the installed host's listing elisions applied.
    assert curation.set_run_archived(storage, "r1", SCOPE, archived=True, profile=toyhost_profile()) is current
    storage.set_eval_run_archived.assert_not_called()
    storage.save_eval_run.assert_not_called()
