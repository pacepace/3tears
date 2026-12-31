"""A launch estimate for a template with no priced history borrows from its matching siblings, and says it did (#948).

``history_launch_pricer`` prices an arm from its own template's priced results, then its earlier revisions'. A new
template has neither, and read ``unpriced`` even while a sibling of the same kind had been priced many times on the
same subject, model, judges, simulator and apparatus: a host then priced it from an unrelated battery, ten times too
high. The pricer now borrows from such a sibling, labelled ``borrowed-history`` with a wider band, and stays unpriced,
naming what is missing, when no sibling matches exactly. A borrowed figure budgets a launch and nothing else.

What a borrowing arm reads is bounded by its answer, not by its siblings' history. The siblings are read in one batch
(#1317). Which of their unmatched runs hold a priced result is a grouped count, asked a bounded batch of runs at a time,
closest first, and stopping at the batch holding the closest priced run: one count over every such run read every
result of the scope's sibling history and ran past a host's statement timeout. Five unpriced siblings and fifty read
out the same price, or the same reason there is none.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from threetears.evals.analysis.lenses.cost_estimate import (
    BORROWED_PREDICTION_METHOD,
    COST_BAND_SAFETY_MARGIN,
    CostObservation,
    compute_borrowed_cost,
)
from threetears.evals.kernel import EvalStorage
from threetears.evals.ops import LaunchArguments, history_launch_pricer, launch_estimate, run_job_id, run_launch
from threetears.evals.run import ArmPrice, ArmQuote
from threetears.evals.schema.models import BudgetStop, EvalTemplate, HoldRefusal
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import DEFAULT_SUBJECT, make_eval_result, make_eval_run
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE, TOYHOST_SUBJECT
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import launched_runs, ops_fixture, settled
from packages.evals.tests.read_path_support import CountingStore, EngineOnlyStore

MODEL = "m-priced"

#: What each of a sibling's six cases costs an observation, its two repeats a little either side: persona-like work,
#: cheap and varying by case more than by repeat.
SIBLING_CASES = [0.0040, 0.0050, 0.0060, 0.0070, 0.0055, 0.0065]

#: The cases the new template's arm plans.
NEW_CASES = 10


def _priced_host() -> tuple[Any, EvalStorage]:
    storage = EvalStorage(InMemoryDocumentStore())
    host, _client = toyhost_launch_host(storage=storage)
    return host.eval_host, storage


def _template(storage: EvalStorage, template_id: str, **changes: Any) -> EvalTemplate:
    template = toyhost_template().model_copy(update={"id": template_id, "name": template_id, **changes})
    storage.save_template(template)
    return template


def _ran(
    storage: EvalStorage, template_id: str, case_costs: list[float], *, repeats: int = 2, **run_fields: Any
) -> None:
    """A finished run of ``template_id`` whose every case was measured ``repeats`` times, each repeat its case's cost
    moved a little either way."""
    fields: dict[str, Any] = {"status": "completed", "subject_snapshot": TOYHOST_SUBJECT, **run_fields}
    run = make_eval_run(scope_id=TOYHOST_SCOPE, template_id=template_id, candidate_model=MODEL, **fields)
    storage.save_eval_run(run)
    for case, cost in enumerate(case_costs):
        for k in range(1, repeats + 1):
            storage.save_eval_result(
                make_eval_result(
                    scope_id=TOYHOST_SCOPE,
                    eval_run_id=run.id,
                    model=MODEL,
                    test_case_id=f"{template_id}-case-{case}",
                    k_iteration=k,
                    cost_usd=cost * (1 + (0.04 if k % 2 else -0.04)),
                )
            )


def _quote(template_id: str, **overrides: Any) -> ArmQuote:
    fields: dict[str, Any] = {
        "scope_id": TOYHOST_SCOPE,
        "template_id": template_id,
        "subject_id": TOYHOST_SUBJECT.subject_id,
        "candidate_model": MODEL,
        "k_runs": 2,
        "case_count": NEW_CASES,
        "n_variations": 0,
        "cassette_mode": "off",
        "judge": None,
        "simulator_model": None,
        "apparatus_settings": {},
        **overrides,
    }
    return ArmQuote(**fields)


def test_a_template_with_no_history_borrows_from_a_matching_sibling_and_says_so() -> None:
    host, storage = _priced_host()
    sibling = _template(storage, "dj_character_v1")
    new = _template(storage, "dj_character_v2")
    _ran(storage, sibling.id, SIBLING_CASES)

    price = history_launch_pricer(host)(_quote(new.id))

    assert price.method_id == BORROWED_PREDICTION_METHOD
    assert price.predicted_usd is not None and price.low_usd is not None and price.band_high_usd is not None
    assert price.basis.startswith(
        f"borrowed from template {sibling.name!r} ({sibling.id!r}), {2 * len(SIBLING_CASES)} result(s): template "
        f"{new.name!r} has no priced result of its own; the same candidate kind, subject, overlays, kind spec, model, "
        "judge"
    ), price.basis
    assert "a budgeting figure only, never a reading" in price.basis
    assert (
        f"Borrowed from {len(SIBLING_CASES)} cases of other templates: the band holds only if the arm's cases cost as "
        "those do." in price.basis
    )

    # Once the new template has priced results of its own, they price it, and nothing is borrowed.
    _ran(storage, new.id, SIBLING_CASES)
    assert history_launch_pricer(host)(_quote(new.id)).method_id == "usage-history"


def test_siblings_that_cost_alike_give_a_band_no_nearer_its_centre_than_the_margin_and_say_why() -> None:
    """A flat per-call rate gives every sibling result one cost; that bounds nothing about how a new case costs."""
    host, storage = _priced_host()
    sibling, new = _template(storage, "persona_a"), _template(storage, "persona_b")
    _ran(storage, sibling.id, [0.005] * 4, repeats=1)

    price = history_launch_pricer(host)(_quote(new.id))

    assert price.central_usd is not None and price.low_usd is not None and price.band_high_usd is not None
    assert price.low_usd == pytest.approx(price.central_usd * (1 - COST_BAND_SAFETY_MARGIN))
    assert price.band_high_usd == pytest.approx(price.central_usd * (1 + COST_BAND_SAFETY_MARGIN))
    assert "The 4 past observations show no spread" in price.basis, price.basis
    assert "If it does, this is at least" not in price.basis, "no coverage is claimed for a spread nobody measured"
    assert "Neither end stands nearer the estimate than 3% of it" in price.basis


def test_a_borrowed_band_says_wider_only_where_it_is() -> None:
    """Cases whose means spread no further than their observations, and a band past the margin: as wide, said so."""
    borrowed = compute_borrowed_cost(
        _observations({"a": [0.002, 0.008], "b": [0.002, 0.008], "c": [0.002, 0.008], "d": [0.002, 0.008]}),
        n_cases=4,
        k_runs=2,
    )

    assert borrowed is not None and borrowed.band_basis is not None
    assert "It is as wide as the band the observations alone give" in borrowed.band_basis, borrowed.band_basis
    assert "wider than" not in borrowed.band_basis and "Neither end" not in borrowed.band_basis


def test_a_borrowed_band_is_wider_than_the_band_the_same_results_give_as_the_templates_own() -> None:
    host, storage = _priced_host()
    sibling, new = _template(storage, "persona_a"), _template(storage, "persona_b")
    _ran(storage, sibling.id, SIBLING_CASES)
    pricer = history_launch_pricer(host)

    borrowed, direct = pricer(_quote(new.id)), pricer(_quote(sibling.id))

    assert direct.method_id == "usage-history"
    assert borrowed.central_usd == pytest.approx(direct.central_usd), "one point estimate from one set of results"
    assert borrowed.low_usd is not None and direct.low_usd is not None
    assert borrowed.band_high_usd is not None and direct.band_high_usd is not None
    assert borrowed.low_usd <= direct.low_usd and borrowed.band_high_usd > direct.band_high_usd


def _unpriced(price: ArmPrice, new: EvalTemplate) -> str:
    assert price.predicted_usd is None and price.method_id is None
    assert f"no priced past result of template {new.id!r}" in price.basis, "what its own history lacks"
    return price.basis


def test_a_template_with_no_sibling_reads_unpriced_saying_neither_it_nor_a_sibling_has_priced_history() -> None:
    host, storage = _priced_host()
    new = _template(storage, "persona_b")

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert f"nor has any other template of kind {new.candidate_kind!r} a priced result on subject " in basis


@pytest.mark.parametrize(
    ("model", "run_fields", "named"),
    [
        ("m-other", {}, "candidate model ('m-other' there, 'm-priced' here)"),
        (MODEL, {"judge_model": "judge-cheap", "model_role_provenance": {"judge": "chosen"}}, "judge ("),
        (MODEL, {"subject_snapshot": DEFAULT_SUBJECT}, "subject ('subject-1' there, 'extractor-config-7' here)"),
        (MODEL, {"overlays": {"page_limit": 40}}, "overlays ({'page_limit': 40} there, {} here)"),
    ],
    ids=["another-model", "another-judge", "another-subject", "other-overlays"],
)
def test_a_sibling_differing_in_a_launch_condition_is_not_drawn_on_and_is_named(
    model: str, run_fields: dict[str, Any], named: str
) -> None:
    host, storage = _priced_host()
    sibling, new = _template(storage, "persona_a"), _template(storage, "persona_b")
    _ran_on(storage, sibling.id, model, **run_fields)

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert f"template {sibling.name!r} ({sibling.id!r})'s priced runs differ in {named}" in basis, basis


def _ran_on(storage: EvalStorage, template_id: str, model: str, **run_fields: Any) -> None:
    """A sibling's finished run on ``model``, launched as ``run_fields`` say and otherwise as the arm will be."""
    fields: dict[str, Any] = {"status": "completed", "subject_snapshot": TOYHOST_SUBJECT, **run_fields}
    run = make_eval_run(scope_id=TOYHOST_SCOPE, template_id=template_id, candidate_model=model, **fields)
    storage.save_eval_run(run)
    for case, cost in enumerate(SIBLING_CASES):
        storage.save_eval_result(
            make_eval_result(
                scope_id=TOYHOST_SCOPE, eval_run_id=run.id, model=model, test_case_id=f"case-{case}", cost_usd=cost
            )
        )


@pytest.mark.parametrize(
    ("sibling_changes", "new_changes", "named"),
    [
        ({"tools_allowed": ["search"]}, {"tools_allowed": ["search", "browse"]}, "the allowed tools"),
        # A kind spec is often exactly what two templates of one kind differ in, and the engine cannot tell its cost.
        ({"kind_spec": {"graded_fields": ["total"]}}, {}, "the kind spec"),
    ],
    ids=["allowed-tools", "kind-spec"],
)
def test_a_sibling_whose_template_spends_otherwise_is_not_drawn_on_and_says_what_differs(
    sibling_changes: dict[str, Any], new_changes: dict[str, Any], named: str
) -> None:
    host, storage = _priced_host()
    sibling = _template(storage, "persona_a", **sibling_changes)
    new = _template(storage, "persona_b", **new_changes)
    _ran(storage, sibling.id, SIBLING_CASES)

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert (
        f"template {sibling.name!r} ({sibling.id!r}) differs from the arm's in {named}, across which a case's cost "
        "cannot be scaled"
    ) in basis, basis


def test_a_sibling_template_of_another_kind_is_never_drawn_on() -> None:
    host, storage = _priced_host()
    sibling = _template(storage, "persona_a", candidate_kind="another-kind")
    new = _template(storage, "persona_b")
    _ran(storage, sibling.id, SIBLING_CASES)

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert sibling.id not in basis


def test_sibling_results_over_too_few_cases_bound_nothing() -> None:
    """Six repeats of one case say how that case costs, not how a new case will."""
    host, storage = _priced_host()
    sibling, new = _template(storage, "persona_a"), _template(storage, "persona_b")
    _ran(storage, sibling.id, [0.005], repeats=6)

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert "cover 1 case(s), too few to bound an arm whose cases are new" in basis, basis


def test_a_template_with_priced_results_of_its_own_never_borrows_however_few() -> None:
    host, storage = _priced_host()
    sibling, new = _template(storage, "persona_a"), _template(storage, "persona_b")
    _ran(storage, sibling.id, SIBLING_CASES)
    _ran(storage, new.id, [0.005])

    price = history_launch_pricer(host)(_quote(new.id))

    assert price.predicted_usd is None and "too few to bound the arm" in price.basis
    assert "borrowed" not in price.basis


def _observations(costs_by_case: dict[str, list[float | None]]) -> list[CostObservation]:
    return [
        CostObservation(eval_run_id="run", model=MODEL, cost_usd=cost, cost_roles=(), test_case_id=case)
        for case, costs in costs_by_case.items()
        for cost in costs
    ]


def test_a_borrowed_estimate_brackets_its_point_estimate_and_counts_what_went_unpriced() -> None:
    borrowed = compute_borrowed_cost(
        _observations({"a": [0.004, 0.0042, None], "b": [0.006, 0.0058], "c": [0.005, 0.0051]}),
        n_cases=10,
        k_runs=2,
        computed_at="2026-11-14T00:00:00+00:00",
    )

    assert borrowed is not None
    predicted = borrowed.predicted
    assert (borrowed.n_historical, borrowed.n_cases, borrowed.n_unpriced_historical) == (6, 3, 1)
    assert predicted.value == pytest.approx(20 * borrowed.mean_cost_per_observation)
    assert predicted.interval_low is not None and predicted.interval_high is not None
    assert predicted.interval_low <= predicted.value <= predicted.interval_high
    assert predicted.method_id == BORROWED_PREDICTION_METHOD


def test_nothing_priced_borrows_nothing() -> None:
    assert compute_borrowed_cost(_observations({"a": [None, None]}), n_cases=3, k_runs=1) is None


# =============================================================================
# Through the toy host: a sibling launched, the new template estimated, then launched under the borrowed figure
# =============================================================================


async def test_a_new_template_launched_after_borrowing_lands_its_own_spend_inside_the_borrowed_band() -> None:
    """Every figure here is the toy extractor's own spend through a real launch, never a figure the test chose.

    The toy's scripts cost each document a fixed amount, so the new template's cases (the same three invoices under
    another template) cost what the sibling's did; what this proves is the path: the sibling's launched history
    priced the new template, the launch admitted it under that borrowed figure, and its spend fell inside the band.
    """
    host = off_loop(ops_fixture).host
    storage = host.eval_host.storage
    sibling, new = off_loop(_template, storage, "toy_sibling"), off_loop(_template, storage, "toy_new")

    def arguments(template: EvalTemplate) -> LaunchArguments:
        return LaunchArguments(
            template_id=template.id, subject_id=TOYHOST_SUBJECT.subject_id, models=[RUN_MODELS[0]], k_runs=2
        )

    (sibling_run,) = await launched_runs(host, await run_launch(host, arguments(sibling), TOYHOST_SCOPE))
    assert (await settled(host, run_job_id(sibling_run))).state == "completed"
    priced = replace(host, launch=replace(host.launch, launch_pricer=history_launch_pricer(host.eval_host)))

    estimate = await launch_estimate(priced, arguments(new), TOYHOST_SCOPE)
    (arm,) = estimate.arms
    assert arm.method_id == BORROWED_PREDICTION_METHOD, arm.basis
    assert f"template {sibling.name!r} ({sibling.id!r}), " in arm.basis
    assert arm.low_usd is not None and arm.band_high_usd is not None and arm.outcome == "admitted", arm

    (new_run,) = await launched_runs(priced, await run_launch(priced, arguments(new), TOYHOST_SCOPE))
    assert (await settled(priced, run_job_id(new_run))).state == "completed"
    spent = sum(
        result.cost_usd or 0.0 for result in off_loop(storage.query_eval_results_by_run, new_run, TOYHOST_SCOPE)
    )
    assert spent > 0.0, "the toy's calls report what they cost"
    assert arm.low_usd <= spent <= arm.band_high_usd, (arm.low_usd, spent, arm.band_high_usd)


# =============================================================================
# What finding the closest priced run reads is bounded by the answer, not by history
# =============================================================================

#: The most runs the pricer names in one grouped count of which runs hold a priced result. A host's store may read every
#: result of every run a count names (a store that reads each path out of each result's whole document does), so one
#: count over a scope's whole history passed a host's statement timeout, and both ``launch_estimate`` and ``run_launch``
#: failed.
PROBE_BATCH = 8


class _PointCountingStore(CountingStore):
    """The reference store naming every read it is asked for, a read of one document by id among them: a template
    read per sibling is a read per sibling."""

    def get(self, doc_id: str, scope_id: str) -> dict[str, Any] | None:
        self.calls.append("get")
        return super().get(doc_id, scope_id)


def _unpriced_run(storage: EvalStorage, template_id: str, model: str, **run_fields: Any) -> str:
    """A sibling's finished run on ``model``, launched as ``run_fields`` say, its two results run unpriced."""
    fields: dict[str, Any] = {"status": "completed", "subject_snapshot": TOYHOST_SUBJECT, **run_fields}
    run = make_eval_run(scope_id=TOYHOST_SCOPE, template_id=template_id, candidate_model=model, **fields)
    storage.save_eval_run(run)
    for k in (1, 2):
        storage.save_eval_result(
            make_eval_result(scope_id=TOYHOST_SCOPE, eval_run_id=run.id, model=model, k_iteration=k, cost_usd=None)
        )
    return run.id


def _probes(counting: CountingStore, *, engine_only: bool = False) -> list[list[str]]:
    """The runs each grouped count named, in order, refusing a count over the whole scope. On the engine's path a count
    is a key read of its runs' results, then their rows a page at a time, so its key read names what it counts."""
    counted = counting.result_key_runs if engine_only else counting.grouped_runs
    assert None not in counted, "a grouped count read every result in the scope"
    return [list(runs or []) for runs in counted]


def _counted_once_each_in_bounded_batches(probes: list[list[str]]) -> list[str]:
    """Every run the probes named, checking each count named at most a batch and no run was asked about twice."""
    assert all(0 < len(batch) <= PROBE_BATCH for batch in probes), [len(batch) for batch in probes]
    named = [run for batch in probes for run in batch]
    assert len(named) == len(set(named)), "a run was asked about twice"
    return named


def _among_unpriced_siblings(
    n_unpriced: int, *, engine_only: bool, with_a_match: bool
) -> tuple[Any, _PointCountingStore, EvalTemplate]:
    """A new template with no history of its own, among ``n_unpriced`` sibling templates each with one run that ran
    unpriced, and a sibling whose one priced run differs from the arm in two conditions while ``n_unpriced`` unpriced
    runs of it differ in one: the closest run it has PRICED is the one a basis names, the farthest of every candidate.
    ``with_a_match``, a sibling launched as the arm will be prices the arm too."""
    counting = _PointCountingStore()
    storage = EvalStorage(EngineOnlyStore(counting) if engine_only else counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    closest = _template(storage, "persona_closest")
    _ran_on(storage, closest.id, "m-other", cassette_mode="replay")
    for index in range(n_unpriced):
        _unpriced_run(storage, closest.id, "m-other")
        _unpriced_run(storage, _template(storage, f"persona_{index:03d}").id, "m-other")
    if with_a_match:
        _ran(storage, _template(storage, "persona_match").id, SIBLING_CASES)
    return host.eval_host, counting, new


def _priced_among(
    *, engine_only: bool, with_a_match: bool
) -> tuple[dict[int, ArmPrice], dict[int, list[str]], dict[int, list[list[str]]]]:
    """The arm's price among 5 unpriced siblings and among 50, the reads each made, in order, and the runs each grouped
    count named."""
    priced: dict[int, ArmPrice] = {}
    reads: dict[int, list[str]] = {}
    probes: dict[int, list[list[str]]] = {}
    for n_unpriced in (5, 50):
        host, counting, new = _among_unpriced_siblings(n_unpriced, engine_only=engine_only, with_a_match=with_a_match)
        counting.calls.clear()
        counting.grouped_runs.clear()
        counting.result_key_runs.clear()
        priced[n_unpriced] = history_launch_pricer(host)(_quote(new.id))
        reads[n_unpriced] = list(counting.calls)
        probes[n_unpriced] = _probes(counting, engine_only=engine_only)
    return priced, reads, probes


@pytest.mark.parametrize("engine_only", [False, True], ids=["store-path", "engine-path"])
def test_an_unpriced_arm_names_its_closest_priced_sibling_run_alike_among_5_or_50_reading_each_closer_run_once(
    engine_only: bool,
) -> None:
    """Each unpriced sibling run had its results read in search of a priced one, a read of results per run per arm:
    about 53 ms a sibling run on a host's document store. Which runs hold a priced result is a grouped count, asked a
    bounded batch at a time, closest first, and the reason the arm is unpriced, closest priced run and all, reads as it
    did.

    Every candidate is an unpriced run differing in one condition (one per unpriced sibling, one more per unpriced
    sibling on the closest) but the priced one, which differs in two: each is asked about once, a batch at a time, the
    priced one last, on either path. On the store's path nothing but those counts grows with the siblings; on the
    engine's a count is a key read and a read per page of its rows, so its reads grow with the batches too."""
    priced, reads, probes = _priced_among(engine_only=engine_only, with_a_match=False)

    launched = f"on {MODEL!r} at cassette mode 'off', judged by None, simulator None and apparatus settings {{}}"
    kind = toyhost_template().candidate_kind
    assert (
        priced[5]
        == priced[50]
        == ArmPrice(
            predicted_usd=None,
            basis=(
                f"no priced past result of template 'persona_new' {launched} is in scope {TOYHOST_SCOPE!r}; nor has any "
                f"other template of kind {kind!r} a priced result on subject {TOYHOST_SUBJECT.subject_id!r} {launched}; "
                "template 'persona_closest' ('persona_closest')'s priced runs differ in candidate model ('m-other' "
                f"there, {MODEL!r} here), cassette mode ('replay' there, 'off' here)"
            ),
        )
    ), priced[5].basis
    for n_unpriced, batches in probes.items():
        assert len(_counted_once_each_in_bounded_batches(batches)) == 2 * n_unpriced + 1, n_unpriced
    if not engine_only:
        assert [call for call in reads[5] if call != "grouped"] == [call for call in reads[50] if call != "grouped"], (
            "what the arm reads beside its bounded counts grew with its unpriced siblings"
        )


@pytest.mark.parametrize("engine_only", [False, True], ids=["store-path", "engine-path"])
def test_a_borrowed_price_reads_out_alike_among_5_or_50_unpriced_siblings_and_asks_nothing_of_their_runs(
    engine_only: bool,
) -> None:
    """Which unmatched sibling runs are priced only names the closest for an arm nothing prices: an arm a sibling
    prices asks nothing of them, and reads the same however many unpriced siblings the scope holds."""
    priced, reads, probes = _priced_among(engine_only=engine_only, with_a_match=True)

    assert priced[5] == priced[50], (priced[5], priced[50])
    assert priced[5].method_id == BORROWED_PREDICTION_METHOD
    assert priced[5].basis.startswith(
        f"borrowed from template 'persona_match' ('persona_match'), {2 * len(SIBLING_CASES)} result(s): "
    ), priced[5].basis
    assert probes == {5: [], 50: []}, "an arm a sibling prices counted the runs that do not match it"
    assert reads[5] == reads[50], "what the arm reads grew with its unpriced siblings"


def _a_near_priced_run_among_a_far_history(n_far: int) -> tuple[Any, CountingStore, EvalTemplate, str]:
    """A new template with no history of its own, a sibling whose one priced run differs from the arm in its candidate
    model alone, and ``n_far`` siblings each with a priced and an unpriced run differing in that and the cassette
    mode: a host's shape, hundreds of runs of same-kind siblings, none launched as the arm will be."""
    counting = CountingStore()
    storage = EvalStorage(counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    _ran_on(storage, _template(storage, "persona_near").id, "m-other")
    [near_run] = [run.id for run in storage.query_eval_runs(TOYHOST_SCOPE) if run.template_id == "persona_near"]
    for index in range(n_far):
        far = _template(storage, f"persona_far_{index:03d}")
        _ran_on(storage, far.id, "m-other", cassette_mode="replay")
        _unpriced_run(storage, far.id, "m-other", cassette_mode="replay")
    return host.eval_host, counting, new, near_run


def test_the_closest_priced_sibling_run_is_found_in_one_bounded_count_however_long_the_scopes_history() -> None:
    """One count over every candidate run named every result of a scope's sibling history, and on a host's document
    store ran past its statement timeout. The closest priced run is asked about first, so the count that finds it is the
    only one, its size the batch's however many siblings the scope holds."""
    priced: dict[int, ArmPrice] = {}
    for n_far in (5, 50):
        host, counting, new, near_run = _a_near_priced_run_among_a_far_history(n_far)
        counting.grouped_runs.clear()
        priced[n_far] = history_launch_pricer(host)(_quote(new.id))
        [batch] = _probes(counting)
        assert near_run in batch and len(batch) == PROBE_BATCH, (n_far, len(batch))

    basis = _unpriced(priced[5], new)
    assert priced[5] == priced[50], (priced[5].basis, priced[50].basis)
    assert basis.endswith(
        f"template 'persona_near' ('persona_near')'s priced runs differ in candidate model ('m-other' there, {MODEL!r} "
        "here)"
    ), basis
    assert "persona_far" not in basis, "only the closest priced run is named"


def test_the_closest_of_several_siblings_priced_runs_is_the_one_named_the_first_sibling_among_as_close() -> None:
    """Siblings priced under other launch conditions: the basis names the run differing in the fewest, and among as
    few the first in the siblings' order, as the closest run within one sibling always was."""
    host, storage = _priced_host()
    new = _template(storage, "persona_new")
    _ran_on(storage, _template(storage, "persona_a").id, "m-other", cassette_mode="replay")
    _ran_on(storage, _template(storage, "persona_b").id, "m-other")
    _ran_on(storage, _template(storage, "persona_c").id, MODEL, cassette_mode="replay")

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert basis.endswith(
        f"; template 'persona_b' ('persona_b')'s priced runs differ in candidate model ('m-other' there, {MODEL!r} "
        "here)"
    ), basis
    assert "'persona_a'" not in basis and "'persona_c'" not in basis, basis


def test_the_search_stops_at_the_middle_batch_holding_the_closest_priced_run_and_asks_about_no_later_batch() -> None:
    """Two batches of runs differing in one condition, all unpriced; then the closest priced run, differing in two,
    first in the third; then two batches of priced runs differing in three. The third count finds it, and no run of
    the last two batches is asked about, priced though each is."""
    counting = CountingStore()
    storage = EvalStorage(counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    nearer = _template(storage, "persona_a").id
    for _run in range(2 * PROBE_BATCH):
        _unpriced_run(storage, nearer, "m-other")
    _ran_on(storage, _template(storage, "persona_b").id, "m-other", cassette_mode="replay")
    for _run in range(PROBE_BATCH - 1):
        _unpriced_run(storage, _template(storage, "persona_c").id, "m-other", cassette_mode="replay")
    for _run in range(2 * PROBE_BATCH):
        _ran_on(storage, _template(storage, "persona_d").id, "m-other", cassette_mode="replay", overlays={"x": 1})
    runs = storage.query_eval_runs(TOYHOST_SCOPE)
    [closest] = [run.id for run in runs if run.template_id == "persona_b"]
    farther = {run.id for run in runs if run.template_id == "persona_d"}
    counting.grouped_runs.clear()

    basis = _unpriced(history_launch_pricer(host.eval_host)(_quote(new.id)), new)

    probes = _probes(counting)
    assert [len(batch) for batch in probes] == [PROBE_BATCH] * 3, [len(batch) for batch in probes]
    assert closest in probes[2] and not farther & set(_counted_once_each_in_bounded_batches(probes))
    assert basis.endswith(
        f"; template 'persona_b' ('persona_b')'s priced runs differ in candidate model ('m-other' there, {MODEL!r} "
        "here), cassette mode ('replay' there, 'off' here)"
    ), basis


def test_with_no_priced_sibling_run_every_run_is_asked_about_once_in_bounded_batches_and_none_is_named() -> None:
    counting = CountingStore()
    storage = EvalStorage(counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    unpriced = [
        _unpriced_run(storage, _template(storage, f"persona_{index:03d}").id, "m-other")
        for index in range(7)
        for _repeat in range(3)
    ]
    counting.grouped_runs.clear()

    basis = _unpriced(history_launch_pricer(host.eval_host)(_quote(new.id)), new)

    assert sorted(_counted_once_each_in_bounded_batches(_probes(counting))) == sorted(unpriced)
    launched = f"on {MODEL!r} at cassette mode 'off', judged by None, simulator None and apparatus settings {{}}"
    assert basis.endswith(
        f"nor has any other template of kind {new.candidate_kind!r} a priced result on subject "
        f"{TOYHOST_SUBJECT.subject_id!r} {launched}"
    ), basis


@pytest.mark.parametrize("engine_only", [False, True], ids=["store-path", "engine-path"])
def test_a_count_over_the_whole_scope_is_seen_on_either_path(engine_only: bool) -> None:
    """The probe the bounds above rest on: a count naming no run reads every result, however the store answers it."""
    counting = CountingStore()
    storage = EvalStorage(EngineOnlyStore(counting) if engine_only else counting)
    _ran(storage, _template(storage, "persona_a").id, SIBLING_CASES)
    counting.result_key_runs.clear()

    storage.result_groups(None, TOYHOST_SCOPE, by=("eval_run_id",), measures={"results": ("count", None)})

    with pytest.raises(AssertionError, match="read every result in the scope"):
        _probes(counting, engine_only=engine_only)


# =============================================================================
# What an unpriced arm's basis names: every reason found, and the closest priced run of every sibling's
# =============================================================================


def _revised(storage: EvalStorage, name: str, *later: dict[str, Any]) -> list[EvalTemplate]:
    """Revision 1 of a template named ``name``, then one revision per ``later``, each its changes on the one before."""
    revisions = [_template(storage, f"{name}-1", name=name)]
    for number, changes in enumerate(later, start=2):
        revisions.append(revisions[-1].model_copy(update={"id": f"{name}-{number}", "revision": number, **changes}))
        storage.save_template(revisions[-1])
    return revisions


def test_an_arm_a_sibling_prices_asks_nothing_of_its_earlier_revisions_unmatched_runs() -> None:
    """Which of an earlier revision's runs are priced only words why the arm is unpriced, so an arm a sibling prices
    is not charged for the search."""
    counting = CountingStore()
    storage = EvalStorage(counting)
    host, _client = toyhost_launch_host(storage=storage)
    first, second = _revised(storage, "persona", {"description": "a reset's new wording"})
    _ran_on(storage, first.id, "m-other")
    _ran(storage, _template(storage, "persona_match").id, SIBLING_CASES)
    counting.grouped_runs.clear()

    price = history_launch_pricer(host.eval_host)(_quote(second.id))

    assert price.method_id == BORROWED_PREDICTION_METHOD, price.basis
    assert _probes(counting) == []


def test_a_walk_a_revision_step_stops_still_says_how_the_revisions_before_the_step_differ() -> None:
    host, storage = _priced_host()
    _first, second, third = _revised(
        storage, "persona", {"tools_allowed": ["search"]}, {"description": "a reset's new wording"}
    )
    _ran_on(storage, second.id, "m-other")

    basis = _unpriced(history_launch_pricer(host)(_quote(third.id)), third)

    assert (
        "; revision 1 of 'persona' cannot price it: the step to revision 2 changed the allowed tools; revision 2's "
        f"priced runs differ in candidate model ('m-other' there, {MODEL!r} here); nor has any other template"
    ) in basis, basis


@pytest.mark.parametrize("near_changes", [{}, {"kind_spec": {"graded_fields": ["total"]}}], ids=["unpriced", "shape"])
def test_a_sibling_whose_matching_run_prices_nothing_is_named_by_its_own_closest_priced_run(
    near_changes: dict[str, Any],
) -> None:
    """A sibling launched as the arm will be that prices nothing (its run went unpriced, or its template spends
    otherwise) is still searched for its closest priced run: here nearer than any other sibling's."""
    host, storage = _priced_host()
    new = _template(storage, "persona_new")
    _ran_on(storage, _template(storage, "persona_far").id, "m-other", cassette_mode="replay")
    near = _template(storage, "persona_near", **near_changes)
    _unpriced_run(storage, near.id, MODEL)
    _ran_on(storage, near.id, "m-other")

    basis = _unpriced(history_launch_pricer(host)(_quote(new.id)), new)

    assert (
        f"template 'persona_near' ('persona_near')'s priced runs differ in candidate model ('m-other' there, {MODEL!r} "
        "here)"
    ) in basis, basis
    assert "'persona_far'" not in basis, "only the closest priced run is named"


# =============================================================================
# A run that recorded whether its results are priced is answered from its own document
# =============================================================================


def _recording(storage: EvalStorage, *, but: frozenset[str] = frozenset()) -> None:
    """Record on every run of the scope whether its results are priced, as its loop does as it ends; ``but`` names
    templates whose runs were stored before runs recorded it."""
    for run in storage.query_eval_runs(TOYHOST_SCOPE):
        if run.template_id not in but:
            results = storage.query_eval_results_by_run(run.id, TOYHOST_SCOPE)
            priced = any(result.cost_usd is not None for result in results)
            storage.save_eval_run(run.model_copy(update={"results_priced": priced}))


@pytest.mark.parametrize("engine_only", [False, True], ids=["store-path", "engine-path"])
@pytest.mark.parametrize("priced_run", [True, False], ids=["one-priced", "none-priced"])
def test_a_history_that_records_whether_it_is_priced_reads_out_alike_and_no_result_is_read(
    engine_only: bool, priced_run: bool
) -> None:
    """The same arm over the same history, before its runs recorded it and after: the same words, no count."""
    counting = CountingStore()
    storage = EvalStorage(EngineOnlyStore(counting) if engine_only else counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    for index in range(PROBE_BATCH + 2):
        _unpriced_run(storage, _template(storage, f"persona_{index:03d}").id, "m-other")
    if priced_run:
        _ran_on(storage, _template(storage, "persona_priced").id, "m-other", cassette_mode="replay")
    pricer = history_launch_pricer(host.eval_host)
    counted = pricer(_quote(new.id))
    _recording(storage)
    counting.grouped_runs.clear()
    counting.result_key_runs.clear()

    recorded = pricer(_quote(new.id))

    assert recorded == counted and recorded.predicted_usd is None
    assert ("'persona_priced'" in recorded.basis) is priced_run
    assert _probes(counting, engine_only=engine_only) == []


def test_only_the_runs_that_recorded_nothing_are_counted_and_only_those_nearer_than_a_recorded_priced_run() -> None:
    """A history part of which was stored before runs recorded it: what the count of every run named is named."""
    counting = CountingStore()
    storage = EvalStorage(counting)
    host, _client = toyhost_launch_host(storage=storage)
    new = _template(storage, "persona_new")
    unrecorded = frozenset({"persona_nearer", "persona_farther"})
    _unpriced_run(storage, _template(storage, "persona_nearer").id, "m-other")
    _unpriced_run(storage, _template(storage, "persona_recorded_unpriced").id, "m-other")
    _ran_on(storage, _template(storage, "persona_priced").id, "m-other", cassette_mode="replay")
    _ran_on(storage, _template(storage, "persona_farther").id, "m-other", cassette_mode="replay", overlays={"x": 1})
    _recording(storage, but=unrecorded)
    [nearer] = [run.id for run in storage.query_eval_runs(TOYHOST_SCOPE) if run.template_id == "persona_nearer"]
    counting.grouped_runs.clear()

    basis = _unpriced(history_launch_pricer(host.eval_host)(_quote(new.id)), new)

    assert _probes(counting) == [[nearer]]
    assert "template 'persona_priced' ('persona_priced')'s priced runs differ in" in basis, basis


# =============================================================================
# What a cap must hold beside the spend for the last trial to be judged
# =============================================================================


def test_a_price_carries_the_most_one_judge_phase_held_over_the_runs_it_is_drawn_from() -> None:
    """Read off what each run recorded, and off the hold a cap refused in a run stored before runs recorded one; from
    the arm's own runs, and from a sibling's when it borrows. A run launched otherwise says nothing of it."""
    host, storage = _priced_host()
    own, new = _template(storage, "own"), _template(storage, "new")
    pricer = history_launch_pricer(host)
    _ran(storage, own.id, SIBLING_CASES)
    assert pricer(_quote(own.id)).judging_hold_usd is None, "no run says"

    refused = BudgetStop(
        currency="cost_usd",
        ceiling=0.1,
        landed_at_stop=0.03,
        landed_final=0.03,
        cells_in_flight=1,
        cells_not_started=9,
        cells_not_judged=1,
        refusal=HoldRefusal(phase="rubric_dims", cause="short", hold=0.23, left=0.07),
    )
    _ran(storage, own.id, SIBLING_CASES, status="budget_stopped", budget_stops=[refused])
    assert pricer(_quote(own.id)).judging_hold_usd == 0.23

    _ran(storage, own.id, SIBLING_CASES, largest_judging_hold_usd=0.31)
    _ran(storage, own.id, SIBLING_CASES, largest_judging_hold_usd=0.9, cassette_mode="replay")
    assert pricer(_quote(own.id)).judging_hold_usd == 0.31
    borrowed = pricer(_quote(new.id))
    assert borrowed.method_id == BORROWED_PREDICTION_METHOD and borrowed.judging_hold_usd == 0.31
