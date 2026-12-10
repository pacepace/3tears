"""What moved in a campaign's evidence since its report was written, and the line the served page opens with.

``threetears.evals.analysis.evidence_moved.evidence_moved`` is the one check the campaign listing's ``why_regenerate``
and the analyst's page a campaign is served both read. ``test_campaign_listing.py`` and
``test_unfinished_run_opens_on_what_stopped_it.py`` hold it through a generated report on every page form; these hold
each wording and the runs the store no longer holds, over the toy host's stored campaign and its evidence assembled
now, standing in for what a report froze:

- a run the report read unfinished that has since been archived, one (``was``) and two (``were``);
- runs that joined the campaign beside one that left it;
- a run the report read unfinished that the campaign still names and the store no longer holds: never read as
  finished, so no line and nothing finished since.
"""

from __future__ import annotations

from packages.evals.tests.ops_support import TOYHOST_SCOPE, ops_fixture

from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.evidence_moved import evidence_moved
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.host import EvalHost

#: The line's close, after what moved.
_CLOSE = "; regenerate the report to read the campaign as it stands."


def _stored() -> tuple[EvalHost, EvalCampaign, CampaignBundle]:
    """The toy host, its stored campaign, and that campaign's evidence assembled now, every run of it finished."""
    fixture = ops_fixture()
    host = fixture.host.eval_host
    frozen = assemble_campaign_bundle(host, fixture.campaign.id, TOYHOST_SCOPE)
    assert frozen.run_ids and not any(aspect.incomplete_runs for aspect in frozen.aspects)
    return host, fixture.campaign, frozen


def _read_unfinished(frozen: CampaignBundle, run_ids: list[str]) -> CampaignBundle:
    """``frozen`` as a report written while ``run_ids`` (runs of its first aspect) had not finished would hold it."""
    first, *rest = frozen.aspects
    assert set(run_ids) <= set(first.run_ids)
    unfinished = first.model_copy(update={"incomplete_runs": dict.fromkeys(run_ids, "cancelled")})
    return frozen.model_copy(update={"aspects": [unfinished, *rest]})


def test_a_run_read_unfinished_and_archived_since_is_said_once_archived() -> None:
    host, campaign, frozen = _stored()
    run_id = frozen.aspects[0].run_ids[0]
    read = _read_unfinished(frozen, [run_id])
    # While it stands unfinished nothing has moved.
    run = host.storage.load_eval_run(run_id, TOYHOST_SCOPE)
    assert run is not None
    host.storage.save_eval_run(run.model_copy(update={"status": "cancelled"}))
    assert evidence_moved(host.storage, frozen.run_ids, campaign, read).line == ""

    host.storage.set_eval_run_archived(run_id, TOYHOST_SCOPE, archived=True)
    moved = evidence_moved(host.storage, frozen.run_ids, campaign, read)
    assert moved.finished_since and not moved.runs_moved
    assert moved.line == f"Written before 1 run it read unfinished was archived{_CLOSE}"


def test_two_runs_read_unfinished_and_archived_since_were_archived() -> None:
    host, campaign, frozen = _stored()
    run_ids = frozen.aspects[0].run_ids[:2]
    assert len(run_ids) == 2, "the toy campaign's first aspect holds two runs"
    for run_id in run_ids:
        host.storage.set_eval_run_archived(run_id, TOYHOST_SCOPE, archived=True)
    moved = evidence_moved(host.storage, frozen.run_ids, campaign, _read_unfinished(frozen, run_ids))
    assert moved.line == f"Written before 2 runs it read unfinished were archived{_CLOSE}"


def test_runs_that_joined_beside_one_that_left_are_each_counted() -> None:
    host, campaign, frozen = _stored()
    first, *rest = campaign.aspects
    moved_runs = first.model_copy(update={"run_ids": [*first.run_ids[1:], "joined-a", "joined-b"]})
    now = campaign.model_copy(update={"aspects": [moved_runs, *rest]})
    moved = evidence_moved(host.storage, frozen.run_ids, now, frozen)
    assert (moved.joined, moved.left, moved.finished_since) == (2, 1, False)
    assert moved.line == f"Written before 2 more runs joined the campaign and 1 run left it{_CLOSE}"


def test_a_run_read_unfinished_that_the_store_no_longer_holds_is_never_read_as_finished() -> None:
    host, campaign, frozen = _stored()
    # The campaign still names the run; the store holds no run under its id.
    first, *rest = campaign.aspects
    named = first.model_copy(update={"run_ids": [*first.run_ids, "gone"]})
    holding = campaign.model_copy(update={"aspects": [named, *rest]})
    aspect, *others = frozen.aspects
    unfinished = aspect.model_copy(
        update={"run_ids": [*aspect.run_ids, "gone"], "incomplete_runs": {"gone": "cancelled"}}
    )
    read = frozen.model_copy(update={"aspects": [unfinished, *others]})
    assert host.storage.load_eval_runs(["gone"], TOYHOST_SCOPE) == []
    moved = evidence_moved(host.storage, read.run_ids, holding, read)
    assert not moved.finished_since and not moved.moved
    assert moved.line == ""
