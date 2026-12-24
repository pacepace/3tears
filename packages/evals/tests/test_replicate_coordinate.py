"""An arm set up twice is two cells: the replicate is recorded on every run, and moves only the runs it set above 1.

The control run twice (an A/A) has to be two cells, or its second set-up merges into the first and nothing can read
one against the other. So which set-up of its arm a run is (``replicate``) is a coordinate of the rig the engine
declares (``Sweepable.no_confound``): every launch records it in the run's ``apparatus_settings``, and a run above 1
is a measurement context and an apparatus class of its own. It is additive, so nothing stored moves: a run at 1, and
every run stored before runs recorded it, keys and classes exactly as it did (the identity goldens are untouched,
``test_identity_golden_keys.py``). And it is a coordinate, never a confound: no confound list, coverage row,
divergence, aliasing read or bisection names it, since the two set-ups differ on purpose.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from threetears.evals.analysis import AnalysisContextBundle, assemble_context_bundle
from threetears.evals.analysis.bundle.design import read_apparatus_levels, read_unconfounded_levels
from threetears.evals.analysis.bundle.observations import classify_apparatus, observations_of
from threetears.evals.analysis.bundle.schema import host_declarations_digest
from threetears.evals.analysis.cells import Cell, pool_observations
from threetears.evals.analysis.reads import bisect_runs
from threetears.evals.kernel import EvalStorage, ValidationFailedError
from threetears.evals.kernel.campaign import SweepArmArguments
from threetears.evals.kernel.host import HostProfile
from threetears.evals.kernel.host.sweepables import (
    CORE_SWEEPABLES,
    RegistrationError,
    RolePins,
    Sweepable,
    SweepableRegistry,
)
from threetears.evals.kernel.identity import derive_context_identity, derive_variant_identity
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.ops import OpsHost, SweepArguments, SweepArm, job_poll, sweep_launch
from threetears.evals.run import LaunchHost, start_run
from threetears.evals.schema import REPLICATE, EvalResult, EvalRun, replicate_of
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.fixtures.toyhost.campaign import (
    TOYHOST_NARROW,
    TOYHOST_WIDE,
    toyhost_aspect_design,
    toyhost_campaign_of_one_aspect,
)
from packages.evals.tests.fixtures.toyhost.corpus import (
    TOYHOST_GRADER_VERSION,
    TOYHOST_SCOPE,
    TOYHOST_SUBJECT,
    ToyhostStorage,
    toyhost_batch,
    toyhost_measurements,
)
from packages.evals.tests.fixtures.toyhost.launch import toyhost_launch_host
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import RUN_MODELS, toyhost_template
from packages.evals.tests.off_loop import off_loop

# =============================================================================
# Launched and recorded
# =============================================================================


def _launching() -> tuple[LaunchHost, EvalStorage]:
    storage = EvalStorage(InMemoryDocumentStore())
    storage.save_template(toyhost_template())
    host, _client = toyhost_launch_host(storage=storage)
    return host, storage


async def _launch(host: LaunchHost, **arguments: Any) -> EvalRun:
    (run,) = await start_run(
        host,
        template_id=toyhost_template().id,
        scope_id=TOYHOST_SCOPE,
        subject_id=TOYHOST_SUBJECT.subject_id,
        models=[RUN_MODELS[0]],
        **arguments,
    )
    async with asyncio.timeout(10):
        while host.job_manager.is_active(run.id):
            await asyncio.sleep(0.01)
    return run


async def test_every_launched_run_records_its_replicate_and_a_first_set_up_keys_as_one_that_recorded_none() -> None:
    host, storage = off_loop(_launching)
    profile = host.eval_host.profile

    first = await _launch(host)

    stored = off_loop(storage.load_eval_run, first.id, TOYHOST_SCOPE)
    assert stored is not None and stored.status == "completed"
    assert stored.apparatus_settings[REPLICATE] == 1, "every launch records which set-up of its arm the run is"
    unrecorded = stored.model_copy(
        update={
            "apparatus_settings": {
                name: value for name, value in stored.apparatus_settings.items() if name != REPLICATE
            },
            "context_key": None,
            "context_components": None,
        }
    )
    assert replicate_of(unrecorded.apparatus_settings) == 1, "a run stored before runs recorded it is the first set-up"
    derived = derive_context_identity(unrecorded, profile)
    assert derived.context_key == stored.context_key, "a first set-up keys as a run that recorded none"


async def test_a_second_set_up_is_a_context_of_its_own_and_the_same_arm() -> None:
    host, _storage = off_loop(_launching)
    profile = host.eval_host.profile

    first = await _launch(host)
    second = await _launch(host, replicate=2)

    assert second.apparatus_settings[REPLICATE] == 2
    assert first.context_key != second.context_key
    assert first.context_components is not None and second.context_components is not None
    moved = {
        name
        for name, value in first.context_components.model_dump().items()
        if value != second.context_components.model_dump()[name]
    }
    assert moved == {"apparatus_settings"}, "the component names what moved"
    variants = {derive_variant_identity(run=run, profile=profile).variant_key for run in (first, second)}
    assert len(variants) == 1, "a second set-up is the same arm"


@pytest.mark.parametrize("given", [0, -1, True, 1.0, "2"])
async def test_a_replicate_that_names_no_set_up_is_refused_before_anything_is_launched(given: object) -> None:
    host, storage = off_loop(_launching)

    with pytest.raises(ValidationFailedError, match="replicate is a whole number from 1"):
        await _launch(host, replicate=given)

    assert off_loop(storage.query_eval_runs, TOYHOST_SCOPE) == []


async def test_the_replicate_is_no_host_apparatus_setting() -> None:
    """A launch sets it as its own argument; named as a host's setting above 1 it is refused, the remedy naming the
    doors that set an arm up again."""
    host, _storage = off_loop(_launching)

    with pytest.raises(ValidationFailedError, match=REPLICATE) as refused:
        await _launch(host, apparatus_settings={REPLICATE: 2})

    assert refused.value.remedy is not None
    assert "SweepArm.replicate=2" in refused.value.remedy and "LaunchRequest.replicate=2" in refused.value.remedy


async def test_a_launch_set_up_as_a_stored_run_was_launched_takes_its_settings_whole() -> None:
    """A caveat's step says to set ``apparatus_settings`` as the arm's runs were launched; a stored run's settings now
    hold ``replicate: 1``, which a launch reads as every recorded setting is compared and leaves out: the new run is
    more of the same arm, in the same context."""
    host, storage = off_loop(_launching)
    first = await _launch(host)
    stored = off_loop(storage.load_eval_run, first.id, TOYHOST_SCOPE)
    assert stored is not None and stored.apparatus_settings[REPLICATE] == 1

    again = await _launch(host, apparatus_settings=dict(stored.apparatus_settings))

    assert again.apparatus_settings == stored.apparatus_settings
    assert again.context_key == stored.context_key


@pytest.mark.parametrize("given", [0, True, "2", 1.5])
def test_a_stored_run_cannot_record_a_replicate_that_names_no_set_up(given: object) -> None:
    with pytest.raises(ValueError, match="replicate is a whole number from 1"):
        make_eval_run(apparatus_settings={REPLICATE: given})


# =============================================================================
# Its own cell, and never a confound
# =============================================================================


def _batch(level: int, *, replicate: int | None = None) -> EvalRun:
    batch = toyhost_batch(
        chunk_tokens=level,
        retriever_top_k=3,
        extraction_schema="v1",
        ocr_engine_version="tess-5.3.1",
        reviewer_pool="pool-a",
        grader_version=TOYHOST_GRADER_VERSION,
    )
    if replicate is None:
        return batch
    return batch.model_copy(
        update={
            "id": str(uuid.uuid5(uuid.UUID(batch.id), f"replicate {replicate}")),
            "apparatus_settings": {**batch.apparatus_settings, REPLICATE: replicate},
        }
    )


#: What each chunk width measured: spend, wall-clock and accuracy per document.
_WIDTHS = {TOYHOST_NARROW: (0.02, 900.0, 0.78), TOYHOST_WIDE: (0.03, 1400.0, 0.91)}


def _measured(batch: EvalRun, profile: HostProfile) -> list[EvalResult]:
    cost, elapsed, accuracy = _WIDTHS[_level(batch)]
    return toyhost_measurements(batch, profile=profile, cost_usd=cost, total_ms=elapsed, field_accuracy=accuracy)


def _bundle(*batches: EvalRun) -> AnalysisContextBundle:
    """The toy campaign over ``batches``, each measured as its chunk width measures."""
    profile = toyhost_profile()
    storage = ToyhostStorage(batches, {batch.id: _measured(batch, profile) for batch in batches})
    campaign = toyhost_campaign_of_one_aspect(
        id="7f3c1c2e-5d0b-4f55-8a43-0d4b6f1c2a90",
        scope_id=TOYHOST_SCOPE,
        name="chunk width sweep",
        subject_id=TOYHOST_SUBJECT.subject_id,
        subject_kind="extractor_config",
        behavior="extract_invoice_fields",
        template_id="",
        run_ids=[batch.id for batch in batches],
        design=toyhost_aspect_design(),
        created_by="test:fixture",
    )
    return assemble_context_bundle(campaign, storage=storage, profile=profile)


def _level(batch: EvalRun) -> int:
    return int(batch.host_payload["toyhost"]["chunk_tokens"])


def _named(bundle: AnalysisContextBundle) -> set[str]:
    """Every dimension any confound list, the catalog or the aliasing read of ``bundle`` names."""
    named = {confound.dimension for confound in bundle.apparatus_confounds}
    named |= {confound.dimension for entry in bundle.coverage for confound in entry.confounded_by}
    named |= {confound.dimension for divergence in bundle.scope_divergences for confound in divergence.confounded_by}
    named |= {factor for group in bundle.aliased_factors for factor in group.factors}
    return named | set(bundle.confound_catalog)


def _cells(*batches: EvalRun) -> tuple[list[Cell], dict[str, str]]:
    """The cell algebra over ``batches``: its cells, and each run's apparatus class id."""
    profile = toyhost_profile()
    results: dict[str, list[ResultView]] = {batch.id: list(_measured(batch, profile)) for batch in batches}
    runs = list(batches)
    levels = read_apparatus_levels(runs, results, profile=profile)
    classes = classify_apparatus(runs, levels, read_unconfounded_levels(runs, results, profile=profile))
    observations, _index = observations_of(runs, results, classes, scope_id=TOYHOST_SCOPE, profile=profile)
    cells, _refused, _next = pool_observations(observations, {c.apparatus_class_id: c for c in classes.values()})
    return cells, {run_id: klass.apparatus_class_id for run_id, klass in classes.items()}


def test_the_control_run_twice_and_a_candidate_are_three_cells_and_the_first_set_ups_keep_their_rig() -> None:
    narrow, wide = _batch(TOYHOST_NARROW), _batch(TOYHOST_WIDE)
    twice = _batch(TOYHOST_NARROW, replicate=2)

    _before, classed_before = _cells(narrow, wide)
    cells, classed = _cells(narrow, wide, twice)

    assert len(cells) == 3
    assert len({cell.variant_key for cell in cells}) == 2, "the control run twice is one arm"
    assert classed[narrow.id] == classed[wide.id] == classed_before[narrow.id] == classed_before[wide.id], (
        "the first set-ups keep the rig they had"
    )
    assert classed[twice.id] != classed[narrow.id], "the second set-up is a class of its own"
    assert REPLICATE not in _named(_bundle(narrow, wide, twice))
    assert _bundle(narrow, wide, twice).host_declarations_digest == _bundle(narrow, wide).host_declarations_digest


def test_a_campaign_with_no_second_set_up_is_classed_as_one_that_recorded_none() -> None:
    narrow, wide = _batch(TOYHOST_NARROW), _batch(TOYHOST_WIDE)
    recorded = [
        batch.model_copy(update={"apparatus_settings": {**batch.apparatus_settings, REPLICATE: 1}})
        for batch in (narrow, wide)
    ]

    assert [cell.apparatus_class_id for cell in _bundle(*recorded).cells] == [
        cell.apparatus_class_id for cell in _bundle(narrow, wide).cells
    ]


def test_the_bisection_names_no_replicate() -> None:
    storage = EvalStorage(InMemoryDocumentStore())
    run_a = make_eval_run(id="run-a", apparatus_settings={REPLICATE: 1})
    run_b = make_eval_run(id="run-b", apparatus_settings={REPLICATE: 2})
    for run in (run_a, run_b):
        storage.save_eval_run(run)

    bisected = bisect_runs(storage, run_a.id, run_b.id, run_a.scope_id, profile=toyhost_profile())

    assert REPLICATE not in {*bisected["differs"], *bisected["same"], *bisected["unknown"]}


def test_the_declarations_digest_is_the_one_a_registry_without_the_replicate_reads() -> None:
    """The partition a replicate makes is carried by the runs that set it, so adding it moved no stored digest."""
    profile = toyhost_profile()
    without = SweepableRegistry(
        [declared for declared in profile.sweepables.declarations if declared.name != REPLICATE],
        roles=profile.sweepables.roles,
    )

    class _Profile:
        sweepables = without
        world = profile.world

    assert host_declarations_digest(profile) == host_declarations_digest(_Profile())  # type: ignore[arg-type]


# =============================================================================
# The flag is registered on apparatus only
# =============================================================================


def _apparatus(**fields: Any) -> Sweepable:
    return Sweepable(
        name="bench_lamp",
        role=fields.pop("role", "apparatus"),
        read=lambda _run, _results: None,
        reader_prose="which bench the run was set up on",
        **fields,
    )


class TestNoConfoundIsRegisteredOnApparatusOnly:
    def test_the_core_replicate_is_a_coordinate_no_scan_reads(self) -> None:
        (declared,) = [d for d in CORE_SWEEPABLES if d.name == REPLICATE]
        assert declared.role == "apparatus" and declared.no_confound and declared.confounds is None
        assert not declared.rig_dimension
        registry = SweepableRegistry(CORE_SWEEPABLES)
        assert registry.unconfounded_coordinates == (declared,)
        assert declared not in registry.rig_dimensions

    def test_one_that_also_states_a_confound_reason_is_refused(self) -> None:
        with pytest.raises(RegistrationError, match="declares no_confound and a confound reason"):
            SweepableRegistry([_apparatus(no_confound="set up again on purpose", confounds="the bench moved")])

    def test_one_also_out_of_the_rig_is_refused(self) -> None:
        with pytest.raises(RegistrationError, match="declares no_confound and no_rig_coordinate"):
            SweepableRegistry([_apparatus(no_confound="set up again on purpose", no_rig_coordinate="never the scan")])

    def test_one_whose_blank_is_an_absence_is_refused(self) -> None:
        with pytest.raises(RegistrationError, match="declares no_confound and indeterminate_when_blank"):
            SweepableRegistry([_apparatus(no_confound="set up again on purpose", indeterminate_when_blank=True)])

    def test_a_blank_reason_is_refused(self) -> None:
        with pytest.raises(RegistrationError, match="declares no_confound blank"):
            SweepableRegistry([_apparatus(no_confound=" ")])

    @pytest.mark.parametrize("role", ["lever", "label"])
    def test_a_lever_or_a_label_declaring_it_is_refused(self, role: str) -> None:
        with pytest.raises(RegistrationError, match=f"is a {role} and declares no_confound"):
            SweepableRegistry([_apparatus(role=role, no_confound="set up again on purpose")])

    def test_a_role_pin_declaring_it_is_refused(self) -> None:
        bench = _apparatus(no_confound="set up again on purpose")
        with pytest.raises(RegistrationError, match="is named as a role pin but declares no_confound"):
            SweepableRegistry([bench], roles=[RolePins(name="bench", pins=("bench_lamp",))])


# =============================================================================
# A sweep declares it
# =============================================================================


def _sweeping() -> tuple[OpsHost, EvalStorage]:
    storage = EvalStorage(InMemoryDocumentStore())
    storage.save_template(toyhost_template())
    launch, _client = toyhost_launch_host(storage=storage)
    return OpsHost(launch=launch), storage


def _sweep(*arms: SweepArm, **overrides: Any) -> SweepArguments:
    return SweepArguments(
        template_id=toyhost_template().id,
        subject_id=TOYHOST_SUBJECT.subject_id,
        campaign_name="the control run twice",
        campaign_behavior="extraction accuracy",
        k_runs=1,
        arms=list(arms),
        **overrides,
    )


_CONTROL = SweepArm(model=RUN_MODELS[0], label="A", overlays={"prompt_style": "terse"})
_CANDIDATE = SweepArm(model=RUN_MODELS[0], label="B", overlays={"prompt_style": "verbose"})


@pytest.mark.parametrize("schedule", ["interleaved", "sequential"])
async def test_a_sweep_runs_the_control_twice_beside_a_candidate_as_three_runs_of_two_arms(schedule: str) -> None:
    host, storage = off_loop(_sweeping)
    twice = _CONTROL.model_copy(update={"label": "A again", "replicate": 2})

    (job,) = (
        await sweep_launch(
            host, _sweep(_CONTROL, twice, _CANDIDATE, arm_schedule=schedule), TOYHOST_SCOPE, created_by="agent:test"
        )
    ).jobs
    async with asyncio.timeout(20):
        while not (status := await job_poll(host, job.job_id, TOYHOST_SCOPE)).done:
            await asyncio.sleep(0.005)

    assert status.state == "completed"
    campaign = off_loop(storage.load_campaign, job.target_id, TOYHOST_SCOPE)
    assert campaign is not None
    runs = off_loop(storage.load_eval_runs, campaign.run_ids, TOYHOST_SCOPE)
    assert [replicate_of(run.apparatus_settings) for run in runs] == [1, 2, 1]
    assert [run.apparatus_settings[REPLICATE] for run in runs] == [1, 2, 1], "every run records it"
    profile = host.launch.eval_host.profile
    variants = [derive_variant_identity(run=run, profile=profile).variant_key for run in runs]
    assert variants[0] == variants[1] != variants[2], "the control run twice is one arm"
    contexts = [run.context_key for run in runs]
    assert contexts[0] == contexts[2] != contexts[1], "the second set-up is a context of its own"


def test_two_arms_that_are_one_condition_are_refused_with_the_remedy_that_runs_one_twice() -> None:
    with pytest.raises(ValueError, match="one arm measured twice.*set replicate=2 on the second"):
        _sweep(_CONTROL, _CONTROL.model_copy(update={"label": "again"}))
    assert _sweep(_CONTROL, _CONTROL.model_copy(update={"label": "again", "replicate": 2})).arms[1].replicate == 2


@pytest.mark.parametrize("given", [0, True, "2"])
def test_a_sweep_arm_s_replicate_names_a_set_up(given: object) -> None:
    with pytest.raises(ValueError):
        SweepArm.model_validate({"model": RUN_MODELS[0], "replicate": given})


def test_a_sweep_records_an_arm_set_up_again_and_leaves_a_first_set_up_out() -> None:
    """So a sweep taken up again launches the arm as it would have, and one stored before reads as its first."""
    assert "replicate" not in SweepArmArguments().model_dump()
    again = SweepArmArguments(replicate=2)
    assert again.model_dump()["replicate"] == 2
    assert SweepArmArguments.model_validate(again.model_dump()) == again
    assert SweepArmArguments.model_validate({}).replicate == 1
