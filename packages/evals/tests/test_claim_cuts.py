"""#1439: a cell records the cut its claims are counted under, and runs counted under two cuts never pool; nor do runs
graded under two definitions of a claim criterion (owner, 2026-12-11).

The cut (``ClaimEvidence.segmentation``) decides how many units a cell has and which unit each claim counts toward, so
it is part of the definition of every per-unit reading and of every reading a host derives from a claim criterion. One
cell has one claim evidence, so its result records one cut (``EvalResult.claim_cut``), graded or lost. The cut joins
the measure-definition coordinate: a campaign, pass^k and a two-run bisection keep runs under two cuts apart, a run
under one cut pools as it always did, a run that lost a criterion on every cell pools with its siblings cut the same
way, and a run holding a tally stored before cuts were recorded pools with nothing (two silences are no match).

The definitions a run's claim criteria were graded under (``EvalResult.claim_fingerprints``) join the same coordinate:
runs graded under two never share a cell, an older run pools again once its cells are graded under today's, and a run
graded under two (re-graded in part) is no pass^k cell's and a rig of its own until the rest are graded again.
"""

from __future__ import annotations

import uuid

import pytest
from collections.abc import Sequence

from threetears.evals.analysis import AnalysisContextBundle, Cell, assemble_context_bundle
from threetears.evals.analysis.lenses.comparison_sets import measure_definition_disclosure
from threetears.evals.analysis.lenses.frontier import PassHatKCellReading
from threetears.evals.analysis.reads import bisect_runs
from threetears.evals.ops.lenses import scope_frontier
from threetears.evals.kernel.claims.cuts import counted_evidence, cut_of, recorded_cut
from threetears.evals.kernel import ControlDeclaration, EvalStorage, SweptAxis, resolve_variant_identity
from threetears.evals.kernel.scoring import (
    PassHatKCell,
    claim_cuts,
    claim_definitions,
    pass_hat_k_cell,
    pass_hat_k_cell_alone,
    pass_hat_k_cell_reason,
)
from threetears.evals.schema import ClaimCut, ClaimEvidence, ClaimTally, EvalResult, EvalRun, Segment, SweepableValue
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import make_campaign
from packages.evals.tests.fixtures.toyhost.corpus import (
    TOYHOST_SCOPE,
    TOYHOST_SUBJECT,
    toyhost_batch,
    toyhost_measurements,
)
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.v15_shapes import V15Design

_CONTROL = "vendor/extractor-pinned"
_CANDIDATE = "vendor/extractor-next"
_CRITERION = "answer.claims"
_NOW = toyhost_profile().measures.definition_digests()
_DEFINITIONS = "measure_definitions"
_CAMPAIGN_ID = "0b6f2d84-3c1e-4a57-9e2d-7f41c8a95e13"

#: The claim definitions the runs below are graded under: invented, an earlier one and today's.
_EARLIER, _TODAY = "c" * 64, "f" * 64

#: A cell's counts under the criterion, its cut set per run.
_TALLY = ClaimTally(
    criterion_fingerprint=_EARLIER, documents_declared=False, units=2, units_with_false=0, session_claims=1
)


def _run(
    model: str, salt: str, cut: str | None, *, lost: bool = False, graded_under: str = _EARLIER
) -> tuple[EvalRun, list[EvalResult]]:
    """One toy batch asking for ``model``, every result's claims counted under ``cut`` (None: a tally stored before
    cuts were recorded) and graded under ``graded_under``, every candidate row naming ``model`` as what answered it.
    ``lost``: every cell lost the criterion (no tally), its cut and definition recorded all the same."""
    batch = toyhost_batch(
        chunk_tokens=512,
        retriever_top_k=3,
        extraction_schema="v1",
        ocr_engine_version="tess-5.3.1",
        reviewer_pool="pool-a",
    )
    run = batch.model_copy(
        update={
            "id": str(uuid.uuid5(uuid.UUID(batch.id), salt)),
            "candidate_model": model,
            "measure_definitions": _NOW,
            "template_digest": "d" * 64,
            "context_key": "e" * 64,
        }
    )
    results = [
        result.model_copy(
            update={
                "usage": [
                    row.model_copy(update={"served_model": model}) if row.role == "candidate" else row
                    for row in result.usage
                ],
                "claim_tallies": {}
                if lost
                else {_CRITERION: _TALLY.model_copy(update={"criterion_fingerprint": graded_under})},
                "claim_failures": {_CRITERION: "provider_error"} if lost else {},
                "claim_fingerprints": {_CRITERION: graded_under},
                "claim_cut": None if cut is None else ClaimCut(segmentation=cut),
            }
        )
        for result in toyhost_measurements(
            run, profile=toyhost_profile(), cost_usd=0.02, total_ms=900.0, field_accuracy=0.8
        )
    ]
    return run, results


def _stored(batches: Sequence[tuple[EvalRun, list[EvalResult]]]) -> EvalStorage:
    """A store holding the batches and one campaign over them, the first batch its control."""

    def write() -> EvalStorage:
        storage = EvalStorage(InMemoryDocumentStore())
        for batch, results in batches:
            storage.save_eval_run(batch)
            for result in results:
                storage.save_eval_result(result)
        control = batches[0][0]
        storage.save_campaign(
            make_campaign(
                id=_CAMPAIGN_ID,
                scope_id=TOYHOST_SCOPE,
                name="claim cuts",
                subject_id=TOYHOST_SUBJECT.subject_id,
                subject_kind="extractor_config",
                behavior="extract_invoice_fields",
                template_id="",
                run_ids=[batch.id for batch, _ in batches],
                declared_design=V15Design(
                    axes=[
                        SweptAxis(
                            axis_id="model",
                            values=[SweepableValue.of(model, display=model) for model in (_CONTROL, _CANDIDATE)],
                            rationale="which extractor model",
                        )
                    ],
                    control=resolve_variant_identity(run=control, profile=toyhost_profile()).variant_key,
                    held_fixed=ControlDeclaration(stimulus="controlled", apparatus="witnessed"),
                    declared_at="2026-03-14T09:30:00+00:00",
                ),
                created_by="test:fixture",
            )
        )
        return storage

    return off_loop(write)


def _bundle(storage: EvalStorage) -> AnalysisContextBundle:
    def read() -> AnalysisContextBundle:
        campaign = storage.load_campaign(_CAMPAIGN_ID, TOYHOST_SCOPE)
        assert campaign is not None
        return assemble_context_bundle(campaign, storage=storage, profile=toyhost_profile())

    return off_loop(read)


def _candidate_cells(bundle: AnalysisContextBundle) -> list[Cell]:
    assert bundle.design.control_arm is not None
    return [cell for cell in bundle.cells if cell.variant_key != bundle.design.control_arm.variant_key]


# =============================================================================
# A campaign's cells
# =============================================================================


def test_runs_of_one_arm_counted_under_one_cut_share_a_cell() -> None:
    bundle = _bundle(
        _stored([_run(_CONTROL, "control", "v2"), _run(_CANDIDATE, "a", "v2"), _run(_CANDIDATE, "b", "v2")])
    )
    (cell,) = _candidate_cells(bundle)
    assert _DEFINITIONS not in cell.unknown_dimensions
    assert bundle.refused_merges == []


def test_runs_of_one_arm_counted_under_two_cuts_share_no_cell() -> None:
    old, new = _run(_CANDIDATE, "old", "v1"), _run(_CANDIDATE, "new", "v2")
    bundle = _bundle(_stored([_run(_CONTROL, "control", "v2"), old, new]))
    cells = _candidate_cells(bundle)
    assert sorted(tuple(cell.observation_ids) for cell in cells) == sorted(
        tuple(sorted(result.id for result in results)) for _run_, results in (old, new)
    ), "each run is a cell of its own"
    (refused,) = bundle.refused_merges
    assert (refused.reason, refused.dimensions) == ("apparatus_differs", [_DEFINITIONS])


def test_a_run_that_lost_the_criterion_on_every_cell_shares_the_cell_of_its_siblings_cut_the_same_way() -> None:
    bundle = _bundle(
        _stored([_run(_CONTROL, "control", "v2"), _run(_CANDIDATE, "a", "v2"), _run(_CANDIDATE, "b", "v2", lost=True)])
    )
    (cell,) = _candidate_cells(bundle)
    assert _DEFINITIONS not in cell.unknown_dimensions
    assert bundle.refused_merges == []


def test_runs_holding_tallies_stored_before_the_cut_was_recorded_pool_with_nothing() -> None:
    bundle = _bundle(
        _stored([_run(_CONTROL, "control", None), _run(_CANDIDATE, "a", None), _run(_CANDIDATE, "b", None)])
    )
    cells = _candidate_cells(bundle)
    assert len(cells) == 2, "two silences are no match"
    assert all(_DEFINITIONS in cell.unknown_dimensions for cell in cells)
    (refused,) = bundle.refused_merges
    assert (refused.reason, refused.dimensions) == ("apparatus_unknown", [_DEFINITIONS])


# =============================================================================
# pass^k, a two-run bisection and a comparison set's disclosure
# =============================================================================


def _cell(run: EvalRun, results: list[EvalResult]) -> PassHatKCell:
    """The run's cell read as stamped (no host to re-derive its context)."""
    return pass_hat_k_cell(
        run, None, served=(run.candidate_model,), cuts=claim_cuts(results), claims=claim_definitions(results)
    )


def test_pass_hat_k_keeps_runs_under_two_cuts_apart_and_a_run_with_no_recorded_cut_alone() -> None:
    v1, v2, v2_again, uncut = (
        _run(_CANDIDATE, "v1", "v1"),
        _run(_CANDIDATE, "v2", "v2"),
        _run(_CANDIDATE, "v2-again", "v2"),
        _run(_CANDIDATE, "uncut", None),
    )
    assert _cell(*v2) == _cell(*v2_again)
    assert pass_hat_k_cell_reason(_cell(*v1), _cell(*v2)) == ("other_measure_definition", "measure_definitions")
    assert pass_hat_k_cell_alone(_cell(*uncut)) == ("no_recorded_measure_definitions", "measure_definitions")


def test_a_bisection_names_the_cut_as_what_differs() -> None:
    (run_a, results_a), (run_b, results_b) = _run(_CANDIDATE, "a", "v1"), _run(_CANDIDATE, "b", "v2")
    storage = _stored([(run_a, results_a), (run_b, results_b)])
    found = off_loop(lambda: bisect_runs(storage, run_a.id, run_b.id, TOYHOST_SCOPE, profile=toyhost_profile()))
    assert _DEFINITIONS in found["differs"]
    shown = found["details"][_DEFINITIONS]
    assert (shown["a"]["claim_cuts"], shown["b"]["claim_cuts"]) == (["v1"], ["v2"])


def _frontier_cells(storage: EvalStorage) -> dict[tuple[str, ...], PassHatKCellReading]:
    """The candidate's pass^k cells as the public frontier read answers them, by the runs each pools."""
    host, _client = toyhost_launch_host(storage=storage)
    frontier = off_loop(scope_frontier, host.eval_host, TOYHOST_SCOPE)
    (subject,) = frontier.subjects
    (point,) = [point for point in subject.points if point.model == _CANDIDATE]
    return {tuple(cell.run_ids): cell for cell in point.pass_hat_k_cells}


def test_the_frontier_says_a_cell_apart_was_cut_otherwise_and_names_both_cuts() -> None:
    a, b, other = _run(_CANDIDATE, "a", "v2"), _run(_CANDIDATE, "b", "v2"), _run(_CANDIDATE, "c", "v1")
    cells = _frontier_cells(_stored([_run(_CONTROL, "control", "v2"), a, b, other]))

    apart = cells[(other[0].id,)]
    assert apart.reason == "other_measure_definition"
    assert "its claims were cut into units under v1 and the headline's under v2" in (apart.detail or "")
    assert "attest_measure_definitions" not in (apart.detail or ""), "an attestation states no cut"


def test_the_frontier_sends_a_cell_with_no_recorded_cut_to_a_re_measure_never_an_attestation() -> None:
    a, b, uncut = _run(_CANDIDATE, "a", "v2"), _run(_CANDIDATE, "b", "v2"), _run(_CANDIDATE, "c", None)
    cells = _frontier_cells(_stored([_run(_CONTROL, "control", "v2"), a, b, uncut]))

    alone = cells[(uncut[0].id,)]
    assert "stored before the cut they were counted under was recorded" in (alone.detail or "")
    assert "run_remeasure" in (alone.detail or "")
    assert "attest_measure_definitions" not in (alone.detail or "")


def test_a_comparison_set_says_the_claims_were_cut_two_ways_and_names_an_unrecorded_cut() -> None:
    runs = [_run(_CANDIDATE, "a", "v1"), _run(_CANDIDATE, "b", "v2"), _run(_CANDIDATE, "c", None)]
    reading = measure_definition_disclosure([run for run, _ in runs], {run.id: results for run, results in runs})
    assert reading.differ and reading.silent
    assert reading.disclosure is not None
    assert "The claims were cut into units in more than one way" in reading.disclosure
    assert "stored before the cut they were counted under was recorded" in reading.disclosure


# =============================================================================
# Claim definitions: runs graded under two never pool (owner, 2026-12-11)
# =============================================================================


def _graded_again(
    batch: tuple[EvalRun, list[EvalResult]], *, cells: int | None = None
) -> tuple[EvalRun, list[EvalResult]]:
    """``batch`` with its first ``cells`` results (every one when None) graded again under today's definition, as an
    applied re-grade leaves each: its tally and fingerprint today's."""
    run, results = batch
    return run, [
        result.model_copy(
            update={
                "claim_tallies": {
                    name: tally.model_copy(update={"criterion_fingerprint": _TODAY})
                    for name, tally in result.claim_tallies.items()
                },
                "claim_fingerprints": dict.fromkeys(result.claim_fingerprints, _TODAY),
            }
        )
        if cells is None or place < cells
        else result
        for place, result in enumerate(results)
    ]


def test_runs_graded_under_two_claim_definitions_share_no_cell_until_both_are_graded_under_todays() -> None:
    older = _run(_CANDIDATE, "older", "v2")
    newer = _run(_CANDIDATE, "newer", "v2", graded_under=_TODAY)
    control = _run(_CONTROL, "control", "v2", graded_under=_TODAY)

    apart = _bundle(_stored([control, older, newer]))
    assert len(_candidate_cells(apart)) == 2, "an older run compares with none graded under today's definition"
    (refused,) = apart.refused_merges
    assert (refused.reason, refused.dimensions) == ("apparatus_differs", [_DEFINITIONS])
    assert pass_hat_k_cell_reason(_cell(*older), _cell(*newer)) == ("other_measure_definition", "measure_definitions")

    regraded = _graded_again(older)
    pooled = _bundle(_stored([control, regraded, newer]))
    (cell,) = _candidate_cells(pooled)
    assert _DEFINITIONS not in cell.unknown_dimensions and pooled.refused_merges == []
    assert _cell(*regraded) == _cell(*newer)


def test_two_older_runs_graded_under_one_earlier_definition_still_pool_with_each_other() -> None:
    a, b = _run(_CANDIDATE, "a", "v2"), _run(_CANDIDATE, "b", "v2")
    assert _cell(*a) == _cell(*b), "one instrument, two runs of it"


def test_a_run_graded_again_in_part_is_no_cell_and_a_rig_of_its_own_until_the_rest_are() -> None:
    newer = _run(_CANDIDATE, "newer", "v2", graded_under=_TODAY)
    partly = _graded_again(_run(_CANDIDATE, "partly", "v2"), cells=1)
    assert claim_definitions(partly[1]) == {_CRITERION: frozenset({_EARLIER, _TODAY})}

    cell = _cell(*partly)
    assert pass_hat_k_cell_alone(cell) == ("changed_context", "unresolved")
    assert cell.unresolved is not None and "more than one definition of claim criteria" in cell.unresolved
    assert "result_regrade_claims" in cell.unresolved
    bundle = _bundle(_stored([_run(_CONTROL, "control", "v2", graded_under=_TODAY), partly, newer]))
    assert any(_DEFINITIONS in each.unknown_dimensions for each in _candidate_cells(bundle)), "a silence, never a match"

    finished = _graded_again(partly)
    assert _cell(*finished) == _cell(*newer)


def test_a_lost_criterion_that_recorded_no_definition_pools_with_nothing() -> None:
    run, results = _run(_CANDIDATE, "silent", "v2", lost=True)
    silent = [result.model_copy(update={"claim_fingerprints": {}}) for result in results]
    assert pass_hat_k_cell_alone(_cell(run, silent)) == ("no_recorded_measure_definitions", "measure_definitions")


def test_a_bisection_names_the_claim_definitions_as_what_differs() -> None:
    (run_a, results_a), (run_b, results_b) = (
        _run(_CANDIDATE, "a", "v2"),
        _run(_CANDIDATE, "b", "v2", graded_under=_TODAY),
    )
    storage = _stored([(run_a, results_a), (run_b, results_b)])
    found = off_loop(lambda: bisect_runs(storage, run_a.id, run_b.id, TOYHOST_SCOPE, profile=toyhost_profile()))
    assert _DEFINITIONS in found["differs"]
    shown = found["details"][_DEFINITIONS]
    assert (shown["a"]["claim_definitions"], shown["b"]["claim_definitions"]) == (
        {_CRITERION: [_EARLIER]},
        {_CRITERION: [_TODAY]},
    )


def test_a_comparison_set_says_the_claims_were_graded_under_two_definitions_and_names_a_run_graded_in_part() -> None:
    runs = [
        _run(_CANDIDATE, "a", "v2"),
        _run(_CANDIDATE, "b", "v2", graded_under=_TODAY),
        _graded_again(_run(_CANDIDATE, "c", "v2"), cells=1),
    ]
    reading = measure_definition_disclosure([run for run, _ in runs], {run.id: results for run, results in runs})
    assert reading.differ and reading.silent
    assert reading.disclosure is not None
    assert "graded under more than one definition of a claim criterion across these runs" in reading.disclosure
    assert f"The cells of {runs[2][0].id} were graded under more than one definition" in reading.disclosure


# =============================================================================
# The one owner of the evidence a cell is counted under
# =============================================================================

_EVIDENCE = ClaimEvidence(
    segmentation="v1",
    segments=(Segment(text="Hello."), Segment(text="First.", unit=0), Segment(text="Second.", unit=1)),
    session={"played": ["a"]},
)
_RECUT = _EVIDENCE.model_copy(
    update={
        "segmentation": "v2",
        "segments": tuple(
            segment.model_copy(update={"unit": place, "tags": {"stop": str(place)}})
            for place, segment in enumerate(_EVIDENCE.segments)
        ),
    }
)


def test_a_cell_graded_under_its_own_evidence_is_counted_under_it_as_stored() -> None:
    assert counted_evidence(None, _EVIDENCE) is _EVIDENCE, "a result stored before cuts were"
    assert counted_evidence(cut_of(_EVIDENCE), _EVIDENCE) is _EVIDENCE


def test_a_recorded_re_cut_places_each_segments_unit_and_tags_and_moves_nothing_else() -> None:
    cut = recorded_cut(_EVIDENCE, _RECUT)
    counted = counted_evidence(cut, _EVIDENCE)
    assert counted == _RECUT
    assert [segment.text for segment in counted.segments] == [segment.text for segment in _EVIDENCE.segments]


@pytest.mark.parametrize(
    ("recut", "refused"),
    [
        (_RECUT.model_copy(update={"segments": _RECUT.segments[:2]}), r"holds 2 segment\(s\)"),
        (
            _RECUT.model_copy(update={"segments": (Segment(text="Hi.", unit=0), *_RECUT.segments[1:])}),
            r"changed the text of segment\(s\) \[0\]",
        ),
        (_RECUT.model_copy(update={"session": {"played": ["b"]}}), "documents or session record"),
    ],
    ids=["dropped", "rewritten", "session"],
)
def test_a_re_cut_that_moves_anything_but_units_and_tags_is_refused(recut: ClaimEvidence, refused: str) -> None:
    with pytest.raises(ValueError, match=refused):
        recorded_cut(_EVIDENCE, recut)


def test_a_cut_that_does_not_place_the_trace_s_evidence_is_refused() -> None:
    placed = recorded_cut(_EVIDENCE, _RECUT)
    assert placed.segments is not None
    with pytest.raises(ValueError, match="records no segments"):
        counted_evidence(ClaimCut(segmentation="v2"), _EVIDENCE)
    with pytest.raises(ValueError, match="places 2 segment"):
        counted_evidence(placed.model_copy(update={"segments": placed.segments[:2]}), _EVIDENCE)
    gapped = (*placed.segments[:2], placed.segments[2].model_copy(update={"unit": 5}))
    with pytest.raises(ValueError, match=r"numbered 0\.\.n-1"):
        counted_evidence(placed.model_copy(update={"segments": gapped}), _EVIDENCE)
