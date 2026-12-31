"""A run records, as its loop ends, whether any result it stored carries a cost (``EvalRun.results_priced``).

A launch pricer looks for the closest priced run among a scope's whole history, and reads it off the runs' own documents
where they say (``tests/test_launch_estimate_borrowed.py`` holds what it reads). So what a run says must hold of the
results stored for it, or not be said:

- **A run that ended** says whether its results are priced.
- **A run taken up again** stops saying it while it goes on, and says it anew as it ends: that its results are priced
  once one it ran is. Where none it ran is, it says nothing, since a row it was to write over may still stand priced.
- **A run one of whose results is deleted** stops saying it, since that may have been its only priced one, and stops
  before the result goes, so a delete that fails leaves nothing false.

Mutations that turn this file red: the launch not handing the answer to ``record_completeness``; a take-up keeping the
last holding's answer; a take-up saying its results are unpriced; a result's delete leaving the run's answer, or
clearing it only once the result is gone.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

from threetears.evals.kernel.errors import StorageError
from threetears.evals.ops import OpsHost, run_job_id
from threetears.evals.run.curation import delete_result
from threetears.evals.schema import EvalRun
from packages.evals.tests.fixtures.toyhost.kind import ScriptedExtractionClient
from packages.evals.tests.fixtures.toyhost.launch import TOYHOST_LAUNCH_SETTINGS
from packages.evals.tests.lease_support import ClockedStore, held_extraction, launched_run, until
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import TOYHOST_SCOPE, ops_fixture, settled
from packages.evals.tests.resume_support import resumed_run


def _run(host: OpsHost, run_id: str) -> EvalRun:
    run = off_loop(host.eval_host.storage.load_eval_run, run_id, TOYHOST_SCOPE)
    assert run is not None
    return run


#: No cap in force: an enforcing one stops a run on its first unpriced result.
_UNCAPPED = TOYHOST_LAUNCH_SETTINGS.model_copy(update={"enforcement_enabled": False})


def _calls_go_unpriced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every extraction from here on report no cost."""
    extract = ScriptedExtractionClient.extract

    async def unpriced(self: ScriptedExtractionClient, request: Any) -> Any:
        unreported: Any = None  # the toy client always reports a cost; a provider need not
        return replace(await extract(self, request), cost_usd=unreported)

    monkeypatch.setattr(ScriptedExtractionClient, "extract", unpriced)


@pytest.mark.parametrize("priced", [True, False])
async def test_a_run_says_as_it_ends_whether_any_result_it_stored_is_priced(
    monkeypatch: pytest.MonkeyPatch, priced: bool
) -> None:
    if not priced:
        _calls_go_unpriced(monkeypatch)
    host = off_loop(ops_fixture, settings=_UNCAPPED).host

    run_id = await launched_run(host)
    assert (await settled(host, run_job_id(run_id))).state == "completed"

    rows = off_loop(host.eval_host.storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)
    assert rows and {row.cost_usd is not None for row in rows} == {priced}
    assert _run(host, run_id).results_priced is priced


@pytest.mark.parametrize(("priced", "said"), [(True, True), (False, None)])
async def test_a_run_taken_up_again_says_nothing_while_it_goes_on_and_then_only_that_its_results_are_priced(
    monkeypatch: pytest.MonkeyPatch, priced: bool, said: bool | None
) -> None:
    if not priced:
        _calls_go_unpriced(monkeypatch)
    gate = held_extraction(monkeypatch)
    host = off_loop(ops_fixture, store=ClockedStore(), settings=_UNCAPPED).host
    manager = host.launch.job_manager
    run_id = await launched_run(host)
    await until(lambda: gate.held >= 1)
    # The second cancel cuts the cells in flight short: rows that spent nothing, which is a cost, and which a take-up
    # writes over.
    assert manager.cancel_job(run_id, reason="shipping a fix") and manager.cancel_job(run_id, reason="shipping a fix")
    await until(lambda: not manager.is_active(run_id))
    assert _run(host, run_id).results_priced is True
    held = gate.held

    await resumed_run(host.launch, run_id, TOYHOST_SCOPE)
    await until(lambda: gate.held > held)
    assert _run(host, run_id).results_priced is None, "what the last holding found is not said while it runs"

    gate.set()
    assert (await settled(host, run_job_id(run_id))).state == "completed"
    assert _run(host, run_id).results_priced is said


@pytest.mark.parametrize("fails", [False, True])
async def test_a_run_says_nothing_of_its_prices_once_one_of_its_results_is_deleted_or_its_delete_failed(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    host = off_loop(ops_fixture, settings=_UNCAPPED).host
    run_id = await launched_run(host)
    await settled(host, run_job_id(run_id))
    assert _run(host, run_id).results_priced is True
    storage = host.eval_host.storage
    result = off_loop(storage.query_eval_results_by_run, run_id, TOYHOST_SCOPE)[0]
    if fails:
        monkeypatch.setattr(storage, "delete_eval_result", lambda *_: False)

    with pytest.raises(StorageError) if fails else nullcontext():
        off_loop(partial(delete_result, confirm=result.id), storage, result, TOYHOST_SCOPE)

    assert (off_loop(storage.load_eval_result, result.id, TOYHOST_SCOPE) is not None) is fails
    assert _run(host, run_id).results_priced is None
