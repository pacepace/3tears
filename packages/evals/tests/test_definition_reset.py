"""Seeded definitions are brought up to date by a drift read and an explicit reset, never in place.

The boot seed is fill-only: once a definition is stored, the store is master and a seed edit never reaches it. So a
release reads drift over its corpus (:func:`definition_drift`: every corpus definition ``current``, ``stale``,
``customized``, ``unknown`` or ``absent``, writing nothing) and resets what it chooses (:func:`reset_definitions`).

Pinned here:

- **A reset writes a new revision, and two revisions never pool** (the property held hardest, so it is first): a
  campaign whose runs span a reset is refused at creation, when a run is added, and when its bundle is assembled,
  naming both revisions; each revision's runs analyse alone. The name resolves to the new revision, the old one
  stays readable by id, and every run, result and case keeps pointing at the revision it ran against.
- **The seed records what it wrote**, and the drift read compares the store with it: a stale definition per doc
  type resets and reads current after.
- **The seed never grows a battery**: a case the corpus adds to a judge template already holding cases is withheld
  (``needs_reset``), with any case set listing it; the drift read calls the template stale, and its reset writes the
  next revision with every case. A first boot seeds a template and its cases together.
- **A customized or unknown definition is refused**, nothing written, every refusal named; ``overwrite_customized``
  accepts it.
- **Live cases the corpus does not carry are carried on asking**: a revision holding them is refused naming
  ``carry_live_cases`` first; under it the new revision holds the corpus's cases and a copy of each, naming its source,
  the drift reads current, and the same reset again writes nothing. It never accepts a customized definition alone,
  and a case set outside the corpus over the archived revision is named, not minted.
- **A pre-.30 row** reads ``unknown``, or ``stale`` when the host supplies the digest of what it seeded then. The
  supplied map is the whole of what the host seeded, so a judge case it does not name reads ``stale`` (never seeded,
  a reset writes it without discard) and one it names that nothing stored matches reads ``customized`` (removed).
- **A template's own cases** (``SeedCorpus.template_cases``) seed with it and reset with it, under the battery's two
  rules: the seed writes a case only into a revision holding no cases (else ``needs_reset``), and on a revision whose
  cases no seed recorded (a host's own pre-.32 seed wrote them) the supplied map is the whole of what was seeded.
- **A case set over a template's own cases** (``SeedCaseSet.template_cases``) seeds ``<name> v1`` over exactly them,
  in order; a name the template does not hold and a set mixing sources are refused naming each; the drift read sees
  an edited list, and a reset re-mints it, alone or with its template.
- **The checks come from the host the call is handed** (``EvalHost.template_checks``), as ``create_template`` reads
  them: the actions take only the corpus, and a host supplying none is refused.
- **``templates_list`` shows each template's revision.**
- **The drift read writes nothing.**
"""

from __future__ import annotations

import copy
import json
import logging
import re
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.actions import Caller, definition_drift_actions, eval_catalogue, standard_tools
from threetears.evals.analysis import assemble_context_bundle
from threetears.evals.analysis.campaigns import add_runs_to_campaign, create_campaign
from threetears.evals.kernel import (
    JUDGE_KIND,
    ConflictError,
    EvalStorage,
    RefusedInput,
    StorageError,
    ValidationFailedError,
)
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.host import TemplateChecks
from threetears.evals.ops import OpsHost, case_rename, templates_list
from threetears.evals.run import (
    DefinitionDrift,
    DefinitionReset,
    SeedCaseSet,
    SeedCorpus,
    SeedJudgeCase,
    SeedOutcome,
    SeedTemplateCase,
    corpus_digests,
    create_template,
    definition_drift,
    freeze_judge_cases,
    load_seed_corpus,
    mint_case_set,
    reset_definitions,
    seed_eval_definitions,
)
from threetears.evals.run.case_sets import resolve_case_set
from threetears.evals.schema import CalibrationRating, CaseSetRef, EvalTemplate, EvalTestCase, RubricDim
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.factories import (
    make_campaign,
    make_eval_result,
    make_eval_run,
    make_judge_config,
    make_rubric_dim,
    memory_storage,
)
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.stored_models import stored_sample
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE
from packages.evals.tests.fixtures.toyhost.host import TOYHOST_TEMPLATE_CHECKS, toyhost_host
from packages.evals.tests.fixtures.toyhost.judge import FAITHFULNESS_DIM, toyhost_judged_template
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.kind import TOY_EXTRACTOR_KIND
from packages.evals.tests.fixtures.toyhost.run import EVERY_FIELD_EMITTED, toyhost_template
from packages.evals.tests.clock_support import frozen_clock


@pytest.fixture(autouse=True)
def _frozen_clock() -> Iterator[None]:
    """Nothing here asserts on the time, so every stamp the code under test makes reads a frozen clock, not the wall's."""
    with frozen_clock():
        yield


TEMPLATE_KEY = f"eval_template/{toyhost_template().name}"


def _corpus(*templates: EvalTemplate) -> SeedCorpus:
    return SeedCorpus(scope_id=TOYHOST_SCOPE, templates=templates)


def _template(description: str = "four cases") -> EvalTemplate:
    return toyhost_template().model_copy(update={"description": description})


def _seed(storage: EvalStorage, corpus: SeedCorpus) -> None:
    seed_eval_definitions(toyhost_host(storage=storage), corpus)


def _reset(storage: EvalStorage, corpus: SeedCorpus, keys: Sequence[str], **kwargs: object):  # type: ignore[no-untyped-def]
    return reset_definitions(toyhost_host(storage=storage), corpus, keys, **kwargs)  # type: ignore[arg-type]


def _run_on(storage: EvalStorage, template: EvalTemplate, run_id: str, cases: int) -> None:
    """A completed run of ``template`` at one model over ``cases`` cases, each with a result."""
    case_ids = [f"{run_id}-case-{i}" for i in range(cases)]
    storage.save_eval_run(
        make_eval_run(
            id=run_id, scope_id=TOYHOST_SCOPE, template_id=template.id, status="completed", test_case_ids=case_ids
        )
    )
    for case_id in case_ids:
        storage.save_eval_result(
            make_eval_result(id=f"{case_id}-result", scope_id=TOYHOST_SCOPE, eval_run_id=run_id, test_case_id=case_id)
        )


def _campaign(run_ids: list[str]) -> EvalCampaign:
    return make_campaign(
        scope_id=TOYHOST_SCOPE,
        name="queue discipline over time",
        subject_id="subject-1",
        subject_kind="s",
        behavior="b",
        run_ids=run_ids,
        created_by="test:fixture",
    )


def _spanning_a_reset() -> tuple[EvalStorage, EvalTemplate, EvalTemplate]:
    """A store whose template was seeded, run over four cases, reset to a new revision, and run over seven."""
    storage, _ = memory_storage()
    _seed(storage, _corpus(_template("four cases")))
    first = storage.load_template_by_name(toyhost_template().name, TOYHOST_SCOPE)
    assert first is not None
    _run_on(storage, first, "run-four", 4)
    _reset(storage, _corpus(_template("seven cases")), [TEMPLATE_KEY])
    second = storage.load_template_by_name(toyhost_template().name, TOYHOST_SCOPE)
    assert second is not None
    _run_on(storage, second, "run-seven", 7)
    return storage, first, second


def test_a_campaign_spanning_a_reset_refuses_to_pool_the_two_revisions() -> None:
    storage, first, second = _spanning_a_reset()

    assert second.id != first.id and (first.revision, second.revision) == (1, 2)
    assert second.description == "seven cases" and not second.archived
    old = storage.load_template(first.id, TOYHOST_SCOPE)
    assert old is not None and old.description == "four cases", "the older revision stays readable by id, unedited"
    assert old.archived, "and is no longer what the name resolves to"
    four = storage.load_eval_run("run-four", TOYHOST_SCOPE)
    assert four is not None and four.template_id == first.id, "a run keeps pointing at the content it ran against"

    profile = toyhost_profile()
    with pytest.raises(ValidationFailedError) as refused:
        assemble_context_bundle(_campaign(["run-four", "run-seven"]), storage=storage, profile=profile)
    said = str(refused.value)
    assert repr(toyhost_template().name) in said and "revision 1" in said and "revision 2" in said, said

    for definition in ({"aspects": [{"label": "b", "run_ids": ["run-four", "run-seven"]}]},):
        with pytest.raises(ValidationFailedError, match="revision"):
            create_campaign(
                storage,
                {"name": "spanning", "subject_id": "subject-1", "behavior": "b", **definition},
                scope_id=TOYHOST_SCOPE,
                created_by="t",
                profile=profile,
                exploratory=True,
            )
    alone = create_campaign(
        storage,
        {
            "name": "four only",
            "subject_id": "subject-1",
            "behavior": "b",
            "aspects": [{"label": "b", "run_ids": ["run-four"]}],
        },
        scope_id=TOYHOST_SCOPE,
        created_by="t",
        profile=profile,
        exploratory=True,
    )
    with pytest.raises(ValidationFailedError, match="revision"):
        add_runs_to_campaign(storage, alone.id, TOYHOST_SCOPE, ["run-seven"], profile=toyhost_profile())
    assert storage.load_campaign(alone.id, TOYHOST_SCOPE).run_ids == ["run-four"], "nothing was attached"  # type: ignore[union-attr]

    each = [
        assemble_context_bundle(_campaign([run_id]), storage=storage, profile=profile)
        for run_id in ("run-four", "run-seven")
    ]
    assert [cell.n_cases for bundle in each for cell in bundle.cells] == [4, 7], "each revision reads alone"


def test_two_templates_sharing_a_name_at_revision_one_are_not_two_revisions_and_pool() -> None:
    """Only a reset writes a revision, always one past the newest: two records under one name, each revision 1, are
    two templates that share a name, and a campaign over runs of both is no pooling of revisions."""
    storage, _ = memory_storage()
    first, second = (_template("four cases").model_copy(update={"id": f"one-name-{n}"}) for n in (1, 2))
    for template in (first, second):
        storage.save_template(template)
    assert first.id != second.id and first.name == second.name and (first.revision, second.revision) == (1, 1)
    _run_on(storage, first, "run-first", 4)
    _run_on(storage, second, "run-second", 4)
    profile = toyhost_profile()

    created = create_campaign(
        storage,
        {
            "name": "one name",
            "subject_id": "subject-1",
            "behavior": "b",
            "aspects": [{"label": "b", "run_ids": ["run-first", "run-second"]}],
        },
        scope_id=TOYHOST_SCOPE,
        created_by="t",
        profile=profile,
        exploratory=True,
    )
    alone = create_campaign(
        storage,
        {
            "name": "first only",
            "subject_id": "subject-1",
            "behavior": "b",
            "aspects": [{"label": "b", "run_ids": ["run-first"]}],
        },
        scope_id=TOYHOST_SCOPE,
        created_by="t",
        profile=profile,
        exploratory=True,
    )
    # A run of the other template is refused by the aspect gathered on the first, for its template, never as a
    # revision: an aspect reads its own template's runs, while a campaign created over both pools them.
    with pytest.raises(ValidationFailedError, match="is gathered on 'one-name-1'") as refused:
        add_runs_to_campaign(storage, alone.id, TOYHOST_SCOPE, ["run-second"], profile=toyhost_profile())
    bundle = assemble_context_bundle(_campaign(["run-first", "run-second"]), storage=storage, profile=profile)

    assert "revision" not in str(refused.value)
    assert created.run_ids == ["run-first", "run-second"]
    assert bundle.cells, "the bundle assembles"


# --- the record, the drift read, and a reset per doc type --------------------------------------------------------

JUDGE_NAME = "Faithfulness judge"
DIM_KEY = "extraction.layout"
CONFIG_DIM = FAITHFULNESS_DIM


def _judge_template() -> EvalTemplate:
    return EvalTemplate(
        scope_id=TOYHOST_SCOPE,
        name=JUDGE_NAME,
        intent="Score how faithfully an extraction reproduces its invoice, as a person would.",
        candidate_kind=JUDGE_KIND,
    )


def _judge_case(name: str, **changes: Any) -> SeedJudgeCase:
    words: dict[str, Any] = {
        "name": name,
        "judge_template": JUDGE_NAME,
        "criterion_template": toyhost_judged_template().name,
        "criterion": FAITHFULNESS_DIM,
        "output": json.dumps({"invoice_number": f"INV-{name}"}),
        "case_material": "Invoice INV-0042 from Acme, total 120.00 EUR, due 2026-11-01.",
        "expected": 1,
        "note": f"case {name}: three of four fields missing is not faithful",
        "author": "reviewer@example.com",
    }
    return SeedJudgeCase(**{**words, **changes})


def _full_corpus(**changes: Any) -> SeedCorpus:
    """A corpus of every seeded doc type: a subject template and a judge template, a rubric dim, a judge config, two
    judge cases and a case set over one of them; ``changes`` replaces any of them."""
    parts: dict[str, Any] = {
        "templates": (toyhost_judged_template(), _judge_template()),
        "rubric_dims": (
            make_rubric_dim(
                scope_id=TOYHOST_SCOPE,
                key=DIM_KEY,
                dim=RubricDim(name=DIM_KEY, description="Fields sit where the invoice put them.", scale="ordinal"),
            ),
        ),
        "judge_configs": (
            make_judge_config(
                scope_id=TOYHOST_SCOPE,
                name="faithfulness-v1",
                rubric_dim_id=CONFIG_DIM,
                prompt_template="Score it.",
                archived=True,
            ),
        ),
        "judge_cases": (_judge_case("a"), _judge_case("b")),
        "case_sets": (SeedCaseSet(name="hard_negatives", template=JUDGE_NAME, judge_cases=("a",)),),
    }
    return SeedCorpus(scope_id=TOYHOST_SCOPE, **{**parts, **changes})


def _drift(storage: EvalStorage, corpus: SeedCorpus, **kwargs: Any) -> DefinitionDrift:
    return definition_drift(toyhost_host(storage=storage), corpus, **kwargs)


def _states(drift: DefinitionDrift) -> dict[str, str]:
    return {reading.key: reading.state for reading in drift.readings}


def _seeded() -> tuple[EvalStorage, InMemoryDocumentStore]:
    storage, store = memory_storage()
    _seed(storage, _full_corpus())
    return storage, store


def test_the_seed_records_what_it_wrote_and_a_fresh_seed_reads_current_everywhere() -> None:
    storage, _ = _seeded()

    drift = _drift(storage, _full_corpus())

    assert set(_states(drift).values()) == {"current"}, drift.render()
    assert sorted(_states(drift)) == sorted(
        [
            f"eval_template/{toyhost_judged_template().name}",
            f"eval_template/{JUDGE_NAME}",
            f"rubric_dim/{DIM_KEY}",
            f"judge_config/{CONFIG_DIM}/faithfulness-v1",
            f"judge_case/{JUDGE_NAME}/a",
            f"judge_case/{JUDGE_NAME}/b",
            "case_set/hard_negatives",
        ]
    )
    assert drift.summary() == "drift: 0 stale, 0 customized, 0 unknown, 0 absent, 7 current"
    assert all(r.seeded_source == "recorded" for r in drift.readings), "every row the seed wrote carries its record"
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert judge is not None
    names = sorted(case.seed_name or "" for case in storage.query_test_cases(TOYHOST_SCOPE, template_id=judge.id))
    assert names == ["a", "b"], "a seeded case keeps the corpus name it was seeded as, readable on the row"


def test_an_absent_definition_reads_absent() -> None:
    storage, _ = memory_storage()

    drift = _drift(storage, _full_corpus())

    assert set(_states(drift).values()) == {"absent"}, drift.render()


def test_the_drift_read_writes_nothing() -> None:
    storage, store = _seeded()
    for template in storage.query_templates(TOYHOST_SCOPE):
        storage.save_template(template.model_copy(update={"seed_digest": None}))
    before = copy.deepcopy(store.documents)
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))

    _drift(storage, moved)
    _drift(storage, moved, seeded_digests=corpus_digests(toyhost_host(storage=storage), _full_corpus()))

    assert store.documents == before


def _template_moved() -> EvalTemplate:
    return toyhost_judged_template().model_copy(update={"description": "now seven cases"})


def test_a_stale_template_resets_to_a_new_revision_and_reads_current() -> None:
    storage, _ = _seeded()
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    key = f"eval_template/{toyhost_judged_template().name}"
    first = storage.load_template_by_name(toyhost_judged_template().name, TOYHOST_SCOPE)

    assert _states(_drift(storage, moved))[key] == "stale"
    reset = _reset(storage, moved, [key])

    (entry,) = reset.reset
    assert (entry.before, entry.written, entry.replaced_id) == ("stale", "revision 2", first.id)  # type: ignore[union-attr]
    assert _states(reset.after)[key] == "current" and set(_states(reset.after).values()) == {"current"}
    assert storage.load_template_by_name(toyhost_judged_template().name, TOYHOST_SCOPE).id == entry.written_id  # type: ignore[union-attr]


def test_a_stale_rubric_dim_resets_to_a_new_record_and_reads_current() -> None:
    storage, _ = _seeded()
    dim = make_rubric_dim(
        scope_id=TOYHOST_SCOPE,
        key=DIM_KEY,
        dim=RubricDim(name=DIM_KEY, description="Every field sits where the invoice put it.", scale="ordinal"),
    )
    moved = _full_corpus(rubric_dims=(dim,))
    key = f"rubric_dim/{DIM_KEY}"
    (old,) = storage.query_rubric_dims(TOYHOST_SCOPE)

    assert _states(_drift(storage, moved))[key] == "stale"
    reset = _reset(storage, moved, [key])

    assert _states(reset.after)[key] == "current"
    active = storage.load_active_rubric_dim(DIM_KEY, TOYHOST_SCOPE)
    assert active is not None and active.id == reset.reset[0].written_id != old.id
    assert storage.load_rubric_dim(old.id, TOYHOST_SCOPE).archived  # type: ignore[union-attr]


def test_a_stale_judge_config_resets_to_a_new_record_and_reads_current() -> None:
    storage, _ = _seeded()
    config = make_judge_config(
        scope_id=TOYHOST_SCOPE,
        name="faithfulness-v1",
        rubric_dim_id=CONFIG_DIM,
        prompt_template="Score it well.",
        archived=True,
    )
    moved = _full_corpus(judge_configs=(config,))
    key = f"judge_config/{CONFIG_DIM}/faithfulness-v1"

    assert _states(_drift(storage, moved))[key] == "stale"
    reset = _reset(storage, moved, [key])

    assert _states(reset.after)[key] == "current"
    configs = storage.query_judge_configs(TOYHOST_SCOPE, rubric_dim_id=CONFIG_DIM)
    assert sorted(c.prompt_template for c in configs) == ["Score it well.", "Score it."], "the old one is kept"


def _judge_case_moved() -> SeedCorpus:
    return _full_corpus(
        judge_cases=(_judge_case("a", note="case a: a missing total is not faithful"), _judge_case("b"))
    )


def _assert_a_new_battery(storage: EvalStorage, first: EvalTemplate, reset: DefinitionReset) -> None:
    """The judge template's revision 2 holds the whole corpus battery and its case set; revision 1 keeps its own."""
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    battery = storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)
    old = storage.query_test_cases(TOYHOST_SCOPE, template_id=first.id)
    assert len(battery) == 2 and not {c.id for c in old} & {c.id for c in battery}
    assert sorted(c.seed_name or "" for c in battery) == ["a", "b"]
    latest = storage.query_case_sets(TOYHOST_SCOPE, name="hard_negatives")[0]
    assert latest.template_id == second.id and latest.version == 2
    assert [entry.key for entry in reset.reset][:4] == [
        f"eval_template/{JUDGE_NAME}",
        f"judge_case/{JUDGE_NAME}/a",
        f"judge_case/{JUDGE_NAME}/b",
        "case_set/hard_negatives",
    ]


def test_a_stale_judge_case_resets_with_its_judge_template_and_its_case_sets() -> None:
    storage, _ = _seeded()
    moved = _judge_case_moved()
    key = f"judge_case/{JUDGE_NAME}/a"
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None

    states = _states(_drift(storage, moved))
    assert states[key] == "stale" and states["case_set/hard_negatives"] == "stale"
    reset = _reset(storage, moved, [key])

    _assert_a_new_battery(storage, first, reset)
    assert len(storage.query_test_cases(TOYHOST_SCOPE, template_id=first.id)) == 2, "revision 1 keeps its battery"


def test_a_case_the_corpus_adds_to_a_seeded_battery_is_withheld_by_the_seed_and_written_by_a_reset() -> None:
    """The seed never grows a battery runs were measured against: a new case waits for a reset's new revision, and
    runs of the two revisions never pool."""
    storage, _ = _seeded()
    grown = _full_corpus(judge_cases=(_judge_case("a"), _judge_case("b"), _judge_case("c")))
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None
    _run_on(storage, first, "run-two", 2)

    boot = seed_eval_definitions(toyhost_host(storage=storage), grown)

    assert boot.created["judge_case"] == 0 and boot.needs_reset == {"judge_case": [f"{JUDGE_NAME}/c"]}
    assert len(storage.query_test_cases(TOYHOST_SCOPE, template_id=first.id)) == 2, "the battery is as it was"
    drift = _drift(storage, grown)
    assert drift.keys("stale") == [f"eval_template/{JUDGE_NAME}", f"judge_case/{JUDGE_NAME}/c"], drift.render()

    reset = _reset(storage, grown, drift.keys("stale"))

    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    battery = storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)
    assert sorted(case.seed_name or "" for case in battery) == ["a", "b", "c"]
    _run_on(storage, second, "run-three", 3)
    with pytest.raises(ValidationFailedError, match="revision 1.*revision 2"):
        assemble_context_bundle(_campaign(["run-two", "run-three"]), storage=storage, profile=toyhost_profile())


def test_a_case_set_listing_a_withheld_case_is_withheld_with_it() -> None:
    storage, _ = _seeded()
    grown = _full_corpus(
        judge_cases=(_judge_case("a"), _judge_case("b"), _judge_case("c")),
        case_sets=(
            SeedCaseSet(name="hard_negatives", template=JUDGE_NAME, judge_cases=("a",)),
            SeedCaseSet(name="smoke", template=JUDGE_NAME, judge_cases=("a", "c")),
        ),
    )

    boot = seed_eval_definitions(toyhost_host(storage=storage), grown)

    assert boot.needs_reset["case_set"] == ["smoke"] and not storage.query_case_sets(TOYHOST_SCOPE, name="smoke")
    assert _states(_drift(storage, grown))["case_set/smoke"] == "stale"


def test_a_first_boot_seeds_a_judge_template_and_its_cases_together() -> None:
    storage, _ = memory_storage()

    boot = seed_eval_definitions(toyhost_host(storage=storage), _full_corpus())

    assert boot.created["judge_case"] == 2 and boot.created["case_set"] == 1 and not boot.needs_reset
    assert set(_states(_drift(storage, _full_corpus())).values()) == {"current"}


def _reworded_subject() -> EvalTemplate:
    """The corpus's subject template, as the store holds it after an operator re-worded its rubric under the same name:
    the faithfulness dimension is gone and a layout one is there."""
    corpus_side = toyhost_judged_template()
    layout = RubricDim(
        name=DIM_KEY, description="Fields sit where the invoice put them.", scale="ordinal", judge="builtin"
    )
    return corpus_side.model_copy(update={"rubric": [layout]})


def _corpus_wording_both_dimensions() -> SeedCorpus:
    corpus_side = toyhost_judged_template()
    layout = RubricDim(
        name=DIM_KEY, description="Fields sit where the invoice put them.", scale="ordinal", judge="builtin"
    )
    subject = corpus_side.model_copy(update={"rubric": [*corpus_side.rubric, layout]})
    return _full_corpus(
        templates=(subject, _judge_template()),
        judge_cases=(_judge_case("a"), _judge_case("b", criterion=DIM_KEY)),
        case_sets=(),
    )


def test_a_judge_case_whose_criterion_the_stored_template_lacks_is_withheld_and_a_reset_writes_it() -> None:
    """The store is master, so a template re-worded under the same name no longer words a corpus case's criterion. That
    drift is repaired by one reset, so it withholds that case (``needs_reset``) and every other case is seeded; it
    used to refuse the whole seed."""
    storage, _ = memory_storage()
    storage.save_template(_reworded_subject())
    storage.save_template(_judge_template())
    corpus = _corpus_wording_both_dimensions()
    key = f"judge_case/{JUDGE_NAME}/a"

    boot = seed_eval_definitions(toyhost_host(storage=storage), corpus)

    assert boot.needs_reset == {"judge_case": [f"{JUDGE_NAME}/a"]} and "RESET IT" in boot.summary()
    assert boot.created["judge_case"] == 1, "the case on the dimension the store still words is seeded"
    assert boot.created["rubric_dim"] == 1 and boot.created["judge_config"] == 1, "everything else is admitted"
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert judge is not None
    assert [c.seed_name for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=judge.id)] == ["b"]
    drift = _drift(storage, corpus)
    assert _states(drift)[key] == "stale", drift.render()
    assert "no dimension" in next(r.reason for r in drift.readings if r.key == key)

    reset = _reset(storage, corpus, [key])

    assert _states(reset.after)[key] == "current", reset.after.render()
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    battery = storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)
    assert sorted(c.seed_name or "" for c in battery) == ["a", "b"]
    again = seed_eval_definitions(toyhost_host(storage=storage), corpus)
    assert not again.needs_reset and again.created["judge_case"] == 0, "a case the battery holds is not withheld again"


def test_a_judge_case_naming_a_criterion_no_template_holds_still_refuses_the_whole_seed() -> None:
    """Only drift a reset repairs is withheld: a criterion the corpus's own template lacks is still a corpus error."""
    storage, _ = memory_storage()
    storage.save_template(_reworded_subject())
    storage.save_template(_judge_template())
    corpus = _full_corpus(
        templates=(toyhost_judged_template(), _judge_template()),
        judge_cases=(_judge_case("a", criterion="extraction.tone"),),
        case_sets=(),
    )

    with pytest.raises(ValidationFailedError, match="has no rubric dimension 'extraction.tone'"):
        seed_eval_definitions(toyhost_host(storage=storage), corpus)

    assert storage.query_test_cases(TOYHOST_SCOPE) == []


def test_a_stale_case_set_whose_cases_are_current_is_a_new_mint_on_the_same_revision() -> None:
    storage, _ = _seeded()
    moved = _full_corpus(case_sets=(SeedCaseSet(name="hard_negatives", template=JUDGE_NAME, judge_cases=("a", "b")),))
    key = "case_set/hard_negatives"
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)

    assert _states(_drift(storage, moved))[key] == "stale"
    reset = _reset(storage, moved, [key])

    assert _states(reset.after)[key] == "current"
    (entry,) = reset.reset
    assert entry.written == "hard_negatives v2"
    latest = storage.query_case_sets(TOYHOST_SCOPE, name="hard_negatives")[0]
    assert latest.template_id == judge.id and len(latest.test_case_ids) == 2  # type: ignore[union-attr]


# --- customized and unknown ----------------------------------------------------------------------------------------


def test_customized_definitions_are_refused_all_named_and_nothing_written_then_accepted_with_discard() -> None:
    storage, store = _seeded()
    subject = storage.load_template_by_name(toyhost_judged_template().name, TOYHOST_SCOPE)
    storage.save_template(subject.model_copy(update={"intent": "an operator's own wording"}))  # type: ignore[union-attr]
    (dim,) = storage.query_rubric_dims(TOYHOST_SCOPE)
    storage.save_rubric_dim(dim.model_copy(update={"archived": True}))
    keys = [f"eval_template/{toyhost_judged_template().name}", f"rubric_dim/{DIM_KEY}"]
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    assert [_states(_drift(storage, moved))[k] for k in keys] == ["customized", "customized"]
    before = copy.deepcopy(store.documents)

    with pytest.raises(ConflictError) as refused:
        _reset(storage, moved, keys)

    said = str(refused.value)
    assert all(key in said for key in keys) and "overwrite_customized=True" in refused.value.remedy, said
    assert store.documents == before, "a refused reset writes nothing"
    reset = _reset(storage, moved, keys, overwrite_customized=True)
    assert [entry.discarded for entry in reset.reset] == [True, True]
    assert all(entry.replaced_id for entry in reset.reset) and reset.render().count("(discarded)") == 2
    assert all(_states(reset.after)[key] == "current" for key in keys)


def test_a_pre_30_row_reads_unknown_and_stale_with_the_digest_the_host_supplies() -> None:
    storage, _ = _seeded()
    for template in storage.query_templates(TOYHOST_SCOPE):
        storage.save_template(template.model_copy(update={"seed_digest": None}))
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    key = f"eval_template/{toyhost_judged_template().name}"
    then = corpus_digests(toyhost_host(storage=storage), _full_corpus())

    unknown = _drift(storage, moved)
    supplied = _drift(storage, moved, seeded_digests=then)

    assert _states(unknown)[key] == "unknown" and _states(supplied)[key] == "stale"
    assert next(r for r in supplied.readings if r.key == key).seeded_source == "supplied"
    assert _states(unknown)[f"eval_template/{JUDGE_NAME}"] == "current", "a row that is the seed's needs no record"
    with pytest.raises(ConflictError, match="unknown"):
        _reset(storage, moved, [key])
    assert _states(_reset(storage, moved, [key], seeded_digests=then).after)[key] == "current"


def test_an_unknown_row_is_reset_with_discard() -> None:
    storage, _ = _seeded()
    for template in storage.query_templates(TOYHOST_SCOPE):
        storage.save_template(template.model_copy(update={"seed_digest": None}))
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    key = f"eval_template/{toyhost_judged_template().name}"

    reset = _reset(storage, moved, [key], overwrite_customized=True)

    assert (reset.reset[0].before, reset.reset[0].discarded) == ("unknown", True)
    assert _states(reset.after)[key] == "current"


GROWN_KEY = f"judge_case/{JUDGE_NAME}/c"


def _grown() -> SeedCorpus:
    """The full corpus with a third judge case, ``c``, the seeded battery never held."""
    return _full_corpus(judge_cases=(_judge_case("a"), _judge_case("b"), _judge_case("c")))


def _seeded_before_30() -> EvalStorage:
    """A seeded store whose templates carry no record of what seeded them, as a store seeded before .30 does."""
    storage, _ = _seeded()
    for template in storage.query_templates(TOYHOST_SCOPE):
        storage.save_template(template.model_copy(update={"seed_digest": None}))
    return storage


def test_a_case_new_to_a_pre_30_battery_reads_stale_when_the_supplied_digests_do_not_name_it() -> None:
    """The host's map is the whole of what it seeded: a case it does not name was never seeded, not unrecorded, so
    it reads stale and a reset writes it with the template's next revision, no discard asked."""
    storage = _seeded_before_30()
    then = corpus_digests(toyhost_host(storage=storage), _full_corpus())
    assert GROWN_KEY not in then

    drift = _drift(storage, _grown(), seeded_digests=then)

    reading = next(r for r in drift.readings if r.key == GROWN_KEY)
    assert reading.state == "stale", drift.render()
    assert reading.reason == (
        f"new to the corpus; never seeded into {JUDGE_NAME!r} (the host's seeded digests do not name it), so only a "
        "reset writes it"
    )
    assert drift.summary() == "drift: 2 stale, 0 customized, 0 unknown, 0 absent, 6 current", drift.render()
    reset = _reset(storage, _grown(), [GROWN_KEY], seeded_digests=then)
    entry = next(e for e in reset.reset if e.key == GROWN_KEY)
    assert (entry.before, entry.written, entry.discarded) == ("stale", "a case of revision 2", False)
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


def test_a_case_the_supplied_digests_name_that_nothing_stored_matches_reads_customized() -> None:
    """Seeded by the host's account and gone from the store: removed by an operator, as for any other definition
    type, so a reset of it needs discard."""
    storage = _seeded_before_30()
    then = corpus_digests(toyhost_host(storage=storage), _grown())
    assert GROWN_KEY in then

    drift = _drift(storage, _grown(), seeded_digests=then)

    reading = next(r for r in drift.readings if r.key == GROWN_KEY)
    assert (reading.state, reading.seeded_source, reading.seeded_digest) == ("customized", "supplied", then[GROWN_KEY])
    assert reading.reason == "seeded as its corpus content, since removed by an operator"
    with pytest.raises(ConflictError, match="customized"):
        _reset(storage, _grown(), [GROWN_KEY], seeded_digests=then)
    reset = _reset(storage, _grown(), [GROWN_KEY], seeded_digests=then, overwrite_customized=True)
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


def test_a_case_new_to_a_pre_30_battery_reads_unknown_with_no_supplied_digests() -> None:
    """With no map at all there is no record anywhere, and the reading stays unknown."""
    storage = _seeded_before_30()

    drift = _drift(storage, _grown())

    reading = next(r for r in drift.readings if r.key == GROWN_KEY)
    assert reading.state == "unknown", drift.render()
    assert reading.reason == f"{JUDGE_NAME!r} was seeded before seeds recorded their cases"
    with pytest.raises(ConflictError, match="unknown"):
        _reset(storage, _grown(), [GROWN_KEY])


def test_discarded_means_a_stored_copy_that_may_be_an_operator_s_was_written_over() -> None:
    """``discarded`` is true only where a stored copy reading customized or unknown was replaced under
    ``overwrite_customized``. A case written fresh, with no stored copy, reads false whatever its state says of the
    host's record, and so does one written over a stale copy: the seed's own."""
    storage = _seeded_before_30()
    template_key = f"eval_template/{JUDGE_NAME}"

    fresh = _reset(storage, _grown(), [template_key])

    grown = next(e for e in fresh.reset if e.key == GROWN_KEY)
    assert (grown.before, grown.replaced_id, grown.discarded) == ("unknown", "", False), fresh.render()
    assert not any(entry.discarded for entry in fresh.reset), fresh.render()
    assert "(discarded)" not in fresh.render()

    storage, _ = _seeded()
    stale = _reset(storage, _judge_case_moved(), [f"judge_case/{JUDGE_NAME}/a"])
    case_a = next(e for e in stale.reset if e.key == f"judge_case/{JUDGE_NAME}/a")
    assert (case_a.before, bool(case_a.replaced_id), case_a.discarded) == ("stale", True, False), stale.render()
    assert not any(entry.discarded for entry in stale.reset), stale.render()

    storage = _seeded_before_30()
    then = corpus_digests(toyhost_host(storage=storage), _grown())
    removed = _reset(storage, _grown(), [GROWN_KEY], seeded_digests=then, overwrite_customized=True)
    gone = next(e for e in removed.reset if e.key == GROWN_KEY)
    assert (gone.before, gone.replaced_id, gone.discarded) == ("customized", "", False), "nothing stored to replace"


def test_a_judge_template_whose_revision_holds_cases_the_corpus_does_not_carry_is_refused_without_discard() -> None:
    storage, _ = _seeded()
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    operators = _judge_case("c", note="an operator's own hard negative").authored(toyhost_judged_template())
    freeze_judge_cases(storage, template=judge, scope_id=TOYHOST_SCOPE, authored=[operators])  # type: ignore[arg-type]
    moved = _full_corpus(
        templates=(toyhost_judged_template(), _judge_template().model_copy(update={"description": "v2"}))
    )
    key = f"eval_template/{JUDGE_NAME}"

    with pytest.raises(ConflictError, match="does not carry"):
        _reset(storage, moved, [key])

    reset = _reset(storage, moved, [key], overwrite_customized=True)
    assert _states(reset.after)[key] == "current"


def test_a_key_the_corpus_does_not_carry_is_refused() -> None:
    storage, _ = _seeded()

    with pytest.raises(ValidationFailedError, match="no definition"):
        _reset(storage, _full_corpus(), ["eval_template/nobody"])


# --- a template's own cases ---------------------------------------------------------------------------------------

SUBJECT = toyhost_template().name


def _own(name: str, **changes: Any) -> SeedTemplateCase:
    """One of the subject template's own cases: a buyer persona and the invoice it sends."""
    fields: dict[str, Any] = {
        "template": SUBJECT,
        "name": name,
        "variation_params": {"invoice": f"INV-{name}"},
        "host_payload": {"persona": f"buyer {name}"},
    }
    return SeedTemplateCase(**{**fields, **changes})


def _own_key(name: str) -> str:
    return f"template_case/{SUBJECT}/{name}"


def _own_corpus(*cases: SeedTemplateCase) -> SeedCorpus:
    return SeedCorpus(scope_id=TOYHOST_SCOPE, templates=(_template(),), template_cases=cases)


def _boot(storage: EvalStorage, corpus: SeedCorpus) -> SeedOutcome:
    return seed_eval_definitions(toyhost_host(storage=storage), corpus)


def _subject(storage: EvalStorage) -> EvalTemplate:
    template = storage.load_template_by_name(SUBJECT, TOYHOST_SCOPE)
    assert template is not None
    return template


def _cases_on(storage: EvalStorage, template: EvalTemplate) -> list[EvalTestCase]:
    return sorted(storage.query_test_cases(TOYHOST_SCOPE, template_id=template.id), key=lambda c: c.name or "")


def test_a_first_boot_seeds_a_template_with_its_own_cases_and_a_second_finds_them_present() -> None:
    storage, _ = memory_storage()
    corpus = _own_corpus(_own("a"), _own("b", stratum="lookalike"))

    first = _boot(storage, corpus)
    again = _boot(storage, corpus)

    assert first.created_keys["template_case"] == [f"{SUBJECT}/a", f"{SUBJECT}/b"] and not first.needs_reset
    assert (again.created["template_case"], again.skipped["template_case"]) == (0, 2) and not again.needs_reset
    stored = _cases_on(storage, _subject(storage))
    assert [(c.name, c.seed_name, c.stratum, c.host_payload) for c in stored] == [
        ("a", "a", None, {"persona": "buyer a"}),
        ("b", "b", "lookalike", {"persona": "buyer b"}),
    ], "a case is stored as the corpus states it, named and recording the corpus name it was seeded as"
    drift = _drift(storage, corpus)
    assert _states(drift) == {TEMPLATE_KEY: "current", _own_key("a"): "current", _own_key("b"): "current"}
    assert all(r.seeded_source == "recorded" for r in drift.readings)


def test_a_case_the_corpus_adds_to_a_seeded_revision_is_withheld_and_a_reset_writes_the_next_with_every_case() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))
    first = _subject(storage)
    grown = _own_corpus(_own("a"), _own("b"))

    boot = _boot(storage, grown)

    assert boot.needs_reset == {"template_case": [f"{SUBJECT}/b"]} and len(_cases_on(storage, first)) == 1
    drift = _drift(storage, grown)
    assert drift.keys("stale") == [TEMPLATE_KEY, _own_key("b")], drift.render()
    assert next(r for r in drift.readings if r.key == TEMPLATE_KEY).reason == (
        "revision 1; its revision lacks 1 corpus case(s), which the seed never adds to a revision holding cases"
    )

    reset = _reset(storage, grown, [_own_key("b")])

    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    assert [(e.key, e.written) for e in reset.reset] == [
        (TEMPLATE_KEY, "revision 2"),
        (_own_key("a"), "a case of revision 2"),
        (_own_key("b"), "a case of revision 2"),
    ]
    second = _subject(storage)
    assert second.revision == 2 and [c.seed_name for c in _cases_on(storage, second)] == ["a", "b"]
    assert [c.seed_name for c in _cases_on(storage, first)] == ["a"], "revision 1 keeps the cases it ran"


def test_a_case_whose_content_changed_reads_stale_and_resets_with_its_template() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))
    moved = _own_corpus(_own("a", host_payload={"persona": "a buyer in a hurry"}))

    states = _states(_drift(storage, moved))
    reset = _reset(storage, moved, [_own_key("a")])

    assert (states[TEMPLATE_KEY], states[_own_key("a")]) == ("stale", "stale")
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    (case,) = _cases_on(storage, _subject(storage))
    assert case.host_payload == {"persona": "a buyer in a hurry"}


def test_a_case_an_operator_relabelled_in_place_reads_customized_and_resets_only_with_discard() -> None:
    storage, _ = memory_storage()
    corpus = _own_corpus(_own("a"))
    _boot(storage, corpus)
    (case,) = _cases_on(storage, _subject(storage))
    storage.save_test_case(case.model_copy(update={"stratum": "boundary"}))

    reading = next(r for r in _drift(storage, corpus).readings if r.key == _own_key("a"))
    with pytest.raises(ConflictError, match="customized"):
        _reset(storage, corpus, [_own_key("a")])
    reset = _reset(storage, corpus, [_own_key("a")], overwrite_customized=True)

    assert (reading.state, reading.seeded_source) == ("customized", "recorded")
    entry = next(e for e in reset.reset if e.key == _own_key("a"))
    assert (entry.before, entry.discarded) == ("customized", True)
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


def test_a_relabelled_stratum_keeps_the_case_s_id_and_content_hash() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a", stratum="plain")))
    template = _subject(storage)
    plain, boundary = (_own("a", stratum=stratum).test_case(template) for stratum in ("plain", "boundary"))
    (case,) = _cases_on(storage, template)

    assert (plain.id, plain.content_hash) == (boundary.id, boundary.content_hash) == (case.id, case.content_hash)
    assert plain.content_hash == _own("a").test_case(template).content_hash, "a stratum is no part of the content"
    assert case.seed_digest == _own("a", stratum="plain").digest() != _own("a", stratum="boundary").digest()


def test_a_stratum_the_corpus_relabels_reads_stale_and_one_an_operator_relabels_reads_customized() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a", stratum="plain")))
    relabelled = _own_corpus(_own("a", stratum="boundary"))

    by_corpus = next(r for r in _drift(storage, relabelled).readings if r.key == _own_key("a"))
    (case,) = _cases_on(storage, _subject(storage))
    storage.save_test_case(case.model_copy(update={"stratum": "boundary"}))
    by_operator = next(
        r for r in _drift(storage, _own_corpus(_own("a", stratum="plain"))).readings if r.key == _own_key("a")
    )

    assert (by_corpus.state, by_corpus.seeded_source) == ("stale", "recorded")
    assert (by_operator.state, by_operator.seeded_source) == ("customized", "recorded")


def test_a_stratified_case_whose_content_changed_reads_stale() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a", stratum="lookalike")))
    moved = _own_corpus(_own("a", stratum="lookalike", host_payload={"persona": "a buyer in a hurry"}))

    assert _states(_drift(storage, moved))[_own_key("a")] == "stale"


def _host_seeded_before_32() -> EvalStorage:
    """A store whose template the engine seeded and whose cases the host's own seed wrote: ``a`` as the corpus has it
    now, ``b`` as it was, neither recording a seed."""
    storage, _ = memory_storage()
    _boot(storage, _own_corpus())
    template = _subject(storage)
    for case in (_own("a"), _own("b", host_payload={"persona": "an old buyer b"})):
        storage.save_test_case(
            EvalTestCase(
                scope_id=TOYHOST_SCOPE,
                template_id=template.id,
                name=case.name,
                variation_params=case.variation_params,
                host_payload=case.host_payload,
            )
        )
    return storage


def test_cases_a_host_seeded_itself_read_by_content_then_name_and_the_supplied_map_is_the_whole_of_what_it_seeded() -> (
    None
):
    storage = _host_seeded_before_32()
    now = _own_corpus(_own("a"), _own("b"), _own("c"))
    then = corpus_digests(
        toyhost_host(storage=storage), _own_corpus(_own("a"), _own("b", host_payload={"persona": "an old buyer b"}))
    )

    unrecorded = _states(_drift(storage, now))
    supplied = _drift(storage, now, seeded_digests=then)
    named_c = _states(_drift(storage, now, seeded_digests={**then, _own_key("c"): _own("c").digest()}))

    assert [unrecorded[_own_key(n)] for n in "abc"] == ["current", "unknown", "unknown"]
    assert [_states(supplied)[_own_key(n)] for n in "abc"] == ["current", "stale", "stale"], supplied.render()
    assert named_c[_own_key("c")] == "customized", "named by the map and stored nowhere: removed since"
    boot = _boot(storage, now)
    assert (
        boot.needs_reset == {"template_case": [f"{SUBJECT}/b", f"{SUBJECT}/c"]} and boot.skipped["template_case"] == 1
    )
    with pytest.raises(ConflictError, match="unknown"):
        _reset(storage, now, supplied.keys("stale"))
    reset = _reset(storage, now, supplied.keys("stale"), seeded_digests=then)
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    assert [c.seed_name for c in _cases_on(storage, _subject(storage))] == ["a", "b", "c"]


def _seeded_beside_two_the_host_wrote() -> tuple[EvalStorage, EvalTemplate, SeedCorpus]:
    """A revision the engine seeded with ``b``, beside ``a`` and ``z`` the host's own seed wrote recording no seed name;
    the corpus now carries ``a`` and ``b``."""
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("b")))
    revision = _subject(storage)
    for name in ("a", "z"):
        storage.save_test_case(
            EvalTestCase(
                scope_id=TOYHOST_SCOPE,
                template_id=revision.id,
                name=name,
                variation_params=_own(name).variation_params,
                host_payload=_own(name).host_payload,
            )
        )
    return storage, revision, _own_corpus(_own("a"), _own("b"))


def _named(storage: EvalStorage, revision: EvalTemplate, name: str) -> EvalTestCase:
    return next(c for c in _cases_on(storage, revision) if c.name == name)


def test_a_case_a_host_seeded_itself_renamed_then_customised_still_reads_customized_and_no_reset_writes_it_twice() -> (
    None
):
    """Drift finds a case stored before seeds recorded ``seed_name`` by its name, so the rename records that name as it;
    a case drift would not find by name takes none."""
    storage, revision, now = _seeded_beside_two_the_host_wrote()
    then = corpus_digests(toyhost_host(storage=storage), now)
    a, z = _named(storage, revision, "a"), _named(storage, revision, "z")

    case_rename(toyhost_host(storage=storage), TOYHOST_SCOPE, a.id, "first-buyer", corpus=now)
    case_rename(toyhost_host(storage=storage), TOYHOST_SCOPE, z.id, "last-buyer", corpus=now)
    renamed = storage.load_test_case(a.id, TOYHOST_SCOPE)
    assert renamed is not None and (renamed.name, renamed.seed_name) == ("first-buyer", "a")
    assert storage.load_test_case(z.id, TOYHOST_SCOPE).seed_name is None  # type: ignore[union-attr]
    storage.save_test_case(renamed.model_copy(update={"host_payload": {"persona": "a buyer in a hurry"}}))

    reading = next(r for r in _drift(storage, now, seeded_digests=then).readings if r.key == _own_key("a"))
    assert (reading.state, reading.stored_id) == ("customized", a.id), reading.line
    with pytest.raises(ConflictError, match="template_case/.*/a: it reads customized"):
        _reset(storage, now, [_own_key("a")], seeded_digests=then)
    assert len(_cases_on(storage, revision)) == 3 and _subject(storage).id == revision.id


async def test_the_rename_action_reads_the_host_s_seed_corpus() -> None:
    storage, revision, now = off_loop(_seeded_beside_two_the_host_wrote)
    a = off_loop(_named, storage, revision, "a")
    host = replace(OpsHost.reading(toyhost_host(storage=storage)), seed_corpus=lambda scope_id: now)
    (tool,) = [tool for tool in eval_catalogue().mount_all(standard_tools()) if tool.action("cases_rename")]

    outcome = await tool.call(
        {"action": "cases_rename", "test_case_id": a.id, "case_name": "first-buyer"},
        host=host,
        caller=Caller(scope_id=TOYHOST_SCOPE, identity="operator"),
    )

    assert not outcome.is_error, outcome.text
    named = off_loop(storage.load_test_case, a.id, TOYHOST_SCOPE)
    assert named is not None and named.seed_name == "a"


def test_a_corpus_refuses_a_template_case_it_cannot_write_naming_each() -> None:
    same = {"variation_params": {}, "host_payload": {"persona": "the same buyer"}}

    with pytest.raises(ValueError) as refused:
        SeedCorpus(
            scope_id=TOYHOST_SCOPE,
            templates=(_template(), _judge_template()),
            template_cases=(
                _own("stray", template="nobody"),
                _own("judged", template=JUDGE_NAME),
                _own("twice"),
                _own("twice", host_payload={"persona": "another"}),
                _own("d", **same),
                _own("e", **same),
            ),
        )

    said = str(refused.value)
    assert "'nobody', which the corpus does not carry" in said and f"judge template {JUDGE_NAME!r}" in said, said
    assert f"two cases of template {SUBJECT!r} named 'twice'" in said and "two identical cases" in said, said


def test_a_corpus_directory_loads_a_template_s_cases_named_by_their_files(tmp_path: Path) -> None:
    (tmp_path / "templates").mkdir()
    (tmp_path / "template_cases").mkdir()
    (tmp_path / "templates" / "probe.json").write_text(
        json.dumps({"name": "probe", "intent": "i", "candidate_kind": TOY_EXTRACTOR_KIND}), encoding="utf-8"
    )
    (tmp_path / "template_cases" / "hurried-buyer.json").write_text(
        json.dumps({"template": "probe", "host_payload": {"persona": "in a hurry"}}), encoding="utf-8"
    )

    corpus = load_seed_corpus(tmp_path, TOYHOST_SCOPE)

    (case,) = corpus.template_cases
    assert (case.name, case.template, case.host_payload) == ("hurried-buyer", "probe", {"persona": "in a hurry"})


# --- a case set over a template's own cases ------------------------------------------------------------------------

MONITOR_KEY = "case_set/persona_monitor"


def _monitor(*cases: str, **changes: Any) -> SeedCaseSet:
    return SeedCaseSet(**{"name": "persona_monitor", "template": SUBJECT, "template_cases": cases, **changes})


def _monitored(*cases: str) -> SeedCorpus:
    return SeedCorpus(
        scope_id=TOYHOST_SCOPE,
        templates=(_template(),),
        template_cases=(_own("a"), _own("b"), _own("c")),
        case_sets=(_monitor(*cases),),
    )


def test_a_set_over_a_template_s_own_cases_seeds_v1_listing_exactly_them_in_order() -> None:
    storage, _ = memory_storage()

    first = _boot(storage, _monitored("c", "a"))
    again = _boot(storage, _monitored("c", "a"))

    assert first.created_keys["case_set"] == ["persona_monitor v1"] and not first.needs_reset
    assert (again.created["case_set"], again.skipped["case_set"]) == (0, 1)
    template = _subject(storage)
    stored, cases = resolve_case_set(
        storage, CaseSetRef(name="persona_monitor", version=1), template=template, scope_id=TOYHOST_SCOPE
    )
    assert [case.seed_name for case in cases] == ["c", "a"], "the set's order, not the corpus's"
    assert stored.tracked is True and stored.seed_digest
    assert _states(_drift(storage, _monitored("c", "a")))[MONITOR_KEY] == "current"


def test_a_set_over_cases_the_host_s_own_seed_stored_with_no_content_hash_reads_current_until_one_is_edited() -> None:
    storage = _host_seeded_before_32()
    corpus = SeedCorpus(
        scope_id=TOYHOST_SCOPE,
        templates=(_template(),),
        template_cases=(_own("a"), _own("b", host_payload={"persona": "an old buyer b"})),
        case_sets=(_monitor("b", "a"),),
    )

    assert _boot(storage, corpus).created_keys["case_set"] == ["persona_monitor v1"]

    assert {case.content_hash for case in _cases_on(storage, _subject(storage))} == {None}
    drift = _drift(storage, corpus)
    assert set(_states(drift).values()) == {"current"}, drift.render()
    (edited, _) = _cases_on(storage, _subject(storage))
    storage.save_test_case(edited.model_copy(update={"host_payload": {"persona": "another buyer"}}))
    assert _states(_drift(storage, corpus))[MONITOR_KEY] == "customized", "the set's cases are read as they are stored"


def test_a_set_over_a_template_s_cases_already_stored_lists_the_stored_ones() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a"), _own("b"), _own("c")))
    held = {case.seed_name: case.id for case in _cases_on(storage, _subject(storage))}

    outcome = _boot(storage, _monitored("b"))

    assert outcome.created_keys["case_set"] == ["persona_monitor v1"]
    (stored,) = storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")
    assert stored.test_case_ids == [held["b"]]


def test_a_set_naming_cases_its_template_does_not_hold_or_mixing_sources_is_refused_naming_each() -> None:
    with pytest.raises(ValueError) as unknown:
        _monitored("a", "nobody", "nothing")
    said = str(unknown.value)
    assert "names template case 'nobody', which the corpus does not carry for template" in said, said
    assert "names template case 'nothing'" in said and "template case 'a'" not in said, said

    with pytest.raises(ValueError) as mixed:
        SeedCorpus(
            scope_id=TOYHOST_SCOPE,
            templates=(_template(),),
            template_cases=(_own("a"),),
            case_sets=(_monitor("a", judge_cases=("hn-1", "hn-2")),),
        )
    said = str(mixed.value)
    assert "case set 'persona_monitor' mixes sources" in said, said
    assert "judge cases 'hn-1', 'hn-2' and template cases 'a'" in said, said

    with pytest.raises(ValueError, match="lists template case 'a' twice"):
        _monitored("a", "a")
    with pytest.raises(ValueError, match="lists no cases"):
        _monitored()


def test_drift_reads_an_edited_list_stale_and_a_reset_mints_the_next_version() -> None:
    storage, _ = memory_storage()
    _boot(storage, _monitored("a"))
    edited = _monitored("b", "a")

    boot = _boot(storage, edited)
    drift = _drift(storage, edited)

    assert boot.skipped["case_set"] == 1, "a scope holding any version is seeded"
    assert drift.keys("stale") == [MONITOR_KEY], drift.render()
    reset = _reset(storage, edited, [MONITOR_KEY])
    assert [(e.key, e.written) for e in reset.reset] == [(MONITOR_KEY, "persona_monitor v2")]
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    latest = storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")[0]
    held = {case.seed_name: case.id for case in _cases_on(storage, _subject(storage))}
    assert latest.version == 2 and latest.test_case_ids == [held["b"], held["a"]]


def test_a_reset_of_the_template_re_mints_its_set_over_the_new_revision() -> None:
    storage, _ = memory_storage()
    _boot(storage, _monitored("b", "a"))
    first = _subject(storage)
    moved = SeedCorpus(
        scope_id=TOYHOST_SCOPE,
        templates=(_template(),),
        template_cases=(_own("a", host_payload={"persona": "a buyer in a hurry"}), _own("b"), _own("c")),
        case_sets=(_monitor("b", "a"),),
    )

    assert _states(_drift(storage, moved))[MONITOR_KEY] == "stale"
    reset = _reset(storage, moved, [_own_key("a")])

    assert (MONITOR_KEY, "persona_monitor v2") in [(e.key, e.written) for e in reset.reset]
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    second = _subject(storage)
    latest = storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")[0]
    held = {case.seed_name: case.id for case in _cases_on(storage, second)}
    assert second.id != first.id and latest.template_id == second.id
    assert latest.test_case_ids == [held["b"], held["a"]]


def test_a_set_listing_a_case_the_seed_withholds_is_withheld_with_it() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))

    boot = _boot(storage, _monitored("a", "b"))

    assert boot.needs_reset["case_set"] == ["persona_monitor"]
    assert not storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")
    assert _states(_drift(storage, _monitored("a", "b")))[MONITOR_KEY] == "stale"


def test_a_corpus_directory_loads_a_set_over_a_template_s_cases(tmp_path: Path) -> None:
    for part in ("templates", "template_cases", "case_sets"):
        (tmp_path / part).mkdir()
    (tmp_path / "templates" / "probe.json").write_text(
        json.dumps({"name": "probe", "intent": "i", "candidate_kind": TOY_EXTRACTOR_KIND}), encoding="utf-8"
    )
    for name in ("calm", "hurried"):
        (tmp_path / "template_cases" / f"{name}.json").write_text(
            json.dumps({"template": "probe", "host_payload": {"persona": name}}), encoding="utf-8"
        )
    (tmp_path / "case_sets" / "monitor.json").write_text(
        json.dumps({"name": "monitor", "template": "probe", "template_cases": ["hurried", "calm"]}), encoding="utf-8"
    )

    corpus = load_seed_corpus(tmp_path, TOYHOST_SCOPE)

    (case_set,) = corpus.case_sets
    assert (case_set.source, case_set.case_names) == ("template_case", ("hurried", "calm"))


# --- the host's checks, and the listing ----------------------------------------------------------------------------


def _refuse(template: EvalTemplate) -> None:
    raise ValidationFailedError(f"no kind here delivers {template.name!r}", remedy="author it for a kind this host has")


ANOTHER = {"name": "another", "intent": "i", "candidate_kind": TOY_EXTRACTOR_KIND}


def test_a_reset_and_create_template_read_one_host_s_checks_and_a_host_with_none_is_refused() -> None:
    storage, _ = _seeded()
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    key = f"eval_template/{toyhost_judged_template().name}"
    refusing = toyhost_host(
        storage=storage,
        template_checks=TemplateChecks(
            require_known_tools_allowed=lambda _tools: None,
            refuse_undeclared_world_seed=lambda _template: None,
            refuse_undeliverable_template=_refuse,
            kinds={},
            refuse_inadmissible_template_case=lambda _case: None,
        ),
    )
    unchecked = toyhost_host(storage=storage, template_checks=None)

    with pytest.raises(ValidationFailedError, match="no kind here delivers"):
        reset_definitions(refusing, moved, [key])
    with pytest.raises(ValidationFailedError, match="no kind here delivers"):
        create_template(refusing, ANOTHER, scope_id=TOYHOST_SCOPE)
    with pytest.raises(RefusedInput, match="supplies no template checks"):
        reset_definitions(unchecked, moved, [key])
    with pytest.raises(RefusedInput, match="supplies no template checks"):
        create_template(unchecked, ANOTHER, scope_id=TOYHOST_SCOPE)
    assert _states(definition_drift(unchecked, moved))[key] == "stale", "a drift read admits nothing, so needs none"


def test_templates_list_shows_each_template_s_revision() -> None:
    storage, first, second = _spanning_a_reset()
    host = toyhost_host(storage=storage)

    active = templates_list(host, TOYHOST_SCOPE).templates
    archived = templates_list(host, TOYHOST_SCOPE, archived=True).templates

    assert [(line.id, line.revision) for line in active] == [(second.id, 2)]
    assert [(line.id, line.revision) for line in archived] == [(first.id, 1)]


# --- the catalogue actions -----------------------------------------------------------------------------------------


def _customized() -> EvalStorage:
    """A seeded store whose subject template an operator edited in place."""
    storage, _ = _seeded()
    subject = storage.load_template_by_name(toyhost_judged_template().name, TOYHOST_SCOPE)
    storage.save_template(subject.model_copy(update={"intent": "an operator's own wording"}))  # type: ignore[union-attr]
    return storage


async def test_the_actions_read_drift_refuse_a_customized_reset_and_reset_with_discard() -> None:
    storage = off_loop(_customized)
    moved = _full_corpus(templates=(_template_moved(), _judge_template()))
    actions = definition_drift_actions(lambda scope_id: moved)
    (tool,) = eval_catalogue(actions).mount_all(standard_tools())[:1]
    eval_host = toyhost_host(storage=storage)
    host, caller = OpsHost.reading(eval_host), Caller(scope_id=TOYHOST_SCOPE, identity="operator")
    key = f"eval_template/{toyhost_judged_template().name}"
    overwrite = {"action": "definitions_reset", "definitions": [key], "overwrite_customized": True}
    checks = replace(eval_host.template_checks, refuse_undeliverable_template=_refuse)  # type: ignore[type-var]
    refusing = OpsHost.reading(replace(eval_host, template_checks=checks))

    drift = await tool.call({"action": "definitions_drift"}, host=host, caller=caller)
    refused = await tool.call({"action": "definitions_reset", "definitions": [key]}, host=host, caller=caller)
    not_deliverable = await tool.call(overwrite, host=refusing, caller=caller)
    reset = await tool.call(overwrite, host=host, caller=caller)
    listed = await tool.call({"action": "templates_list"}, host=host, caller=caller)

    assert drift.text.splitlines()[0] == "drift: 0 stale, 1 customized, 0 unknown, 0 absent, 6 current", drift.text
    assert refused.is_error and key in refused.text and "overwrite_customized" in refused.text, refused.text
    assert not_deliverable.is_error and "no kind here delivers" in not_deliverable.text, "the checks of the host called"
    assert not reset.is_error and f"{key}: customized -> revision 2" in reset.text, reset.text
    assert listed.structured is not None
    revisions = {line["name"]: line["revision"] for line in listed.structured["templates"]}
    assert revisions == {toyhost_judged_template().name: 2, JUDGE_NAME: 1}, revisions
    assert reset.text.splitlines()[-1] == "drift: 0 stale, 0 customized, 0 unknown, 0 absent, 7 current"


def test_a_template_whose_every_revision_is_archived_is_absent_to_the_seed_on_every_boot() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus())
    retired = _subject(storage)
    storage.save_template(retired.model_copy(update={"archived": True}))
    corpus = _own_corpus(_own("a"), _own("b"))

    first = _boot(storage, corpus)
    again = _boot(storage, corpus)

    for outcome in (first, again):
        assert outcome.archived == {"template_case": [f"{SUBJECT}/a", f"{SUBJECT}/b"]}
        assert (outcome.created["template_case"], outcome.skipped["template_case"]) == (0, 0)
        assert outcome.failed["template_case"] == 0 and not outcome.needs_reset and not outcome.conflicted
        assert not outcome.nothing_to_do
        assert "its template is archived (" + f"{SUBJECT}/a" in outcome.summary()
    assert _cases_on(storage, retired) == [], "no revision of a retired template is written into"


def test_a_case_set_over_a_retired_template_is_named_archived_not_failed_and_is_not_stored() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus())
    storage.save_template(_subject(storage).model_copy(update={"archived": True}))
    corpus = _monitored("a", "b")

    boot = _boot(storage, corpus)

    assert boot.archived["case_set"] == ["persona_monitor"]
    assert boot.failed["case_set"] == 0
    assert not storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")


def test_a_set_listing_a_template_case_an_operator_archived_is_withheld_on_every_boot() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a"), _own("b"), _own("c")))
    retired = next(case for case in _cases_on(storage, _subject(storage)) if case.name == "b")
    storage.save_test_case(retired.model_copy(update={"archived": True}))

    for outcome in (_boot(storage, _monitored("a", "b")), _boot(storage, _monitored("a", "b"))):
        assert outcome.archived == {"case_set": ["persona_monitor"]} and outcome.failed["case_set"] == 0
        assert outcome.skipped["template_case"] == 3, "the archived case is stored, so its slot is taken"
    assert not storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")
    assert _boot(storage, _monitored("a", "c")).created_keys["case_set"] == ["persona_monitor v1"]


def test_a_case_set_over_a_template_name_the_store_holds_as_a_judge_is_named_conflicted_not_failed() -> None:
    storage, _ = memory_storage()
    storage.save_template(
        EvalTemplate(
            scope_id=TOYHOST_SCOPE, name=SUBJECT, intent="A judge that holds this name.", candidate_kind=JUDGE_KIND
        )
    )

    boot = _boot(storage, _monitored("a", "b"))

    assert boot.conflicted["case_set"] == ["persona_monitor"]
    assert boot.failed["case_set"] == 0
    assert not storage.query_case_sets(TOYHOST_SCOPE, name="persona_monitor")


def test_a_template_with_one_live_revision_seeds_its_cases_though_an_older_revision_is_archived() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))
    first = _subject(storage)
    storage.save_template(first.model_copy(update={"archived": True}))
    storage.save_template(first.model_copy(update={"id": "live-rev-2", "revision": 2, "archived": False}))

    boot = _boot(storage, _own_corpus(_own("a")))

    assert not boot.archived and boot.created_keys["template_case"] == [f"{SUBJECT}/a"]


def _store_nameless(storage: EvalStorage, name: str, **changes: Any) -> EvalTestCase:
    """Seed ``name``'s case, then blank its stored name as a case stored before names existed reads."""
    _boot(storage, _own_corpus(_own(name, **changes)))
    (case,) = _cases_on(storage, _subject(storage))
    blank = case.model_copy(update={"name": None})
    storage.save_test_case(blank)
    return blank


def test_the_seed_names_a_stored_nameless_case_from_the_corpus_case_of_its_content_and_changes_nothing_else() -> None:
    storage, _ = memory_storage()
    blank = _store_nameless(storage, "a")
    corpus = _own_corpus(_own("a"))

    first = _boot(storage, corpus)
    again = _boot(storage, corpus)

    (case,) = _cases_on(storage, _subject(storage))
    assert first.named == {"template_case": [f"{SUBJECT}/a"]} and first.total_named == 1 and not first.nothing_to_do
    assert not again.named, "a second boot finds it named"
    assert case.name == "a"
    assert (case.id, case.content_hash, case.seed_digest) == (blank.id, blank.content_hash, blank.seed_digest)


def test_the_seed_never_overwrites_a_stored_name_with_the_corpus_s() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))
    (case,) = _cases_on(storage, _subject(storage))
    storage.save_test_case(case.model_copy(update={"name": "double-charge"}))

    boot = _boot(storage, _own_corpus(_own("a")))

    assert not boot.named
    assert _cases_on(storage, _subject(storage))[0].name == "double-charge"


class _NameRefusingStorage(EvalStorage):
    """A store that refuses every conditional test-case write, as a store down for writes refuses the name fill."""

    def save_test_case(self, test_case: EvalTestCase, *, if_match: str | None = None) -> None:
        if if_match is not None:
            raise StorageError("the document store is read-only for maintenance")
        super().save_test_case(test_case, if_match=if_match)


class _ContendedStorage(EvalStorage):
    """A store where another writer writes each test case just after the seed reads it with its token."""

    def load_test_case_with_etag(self, test_case_id: str, scope_id: str) -> tuple[EvalTestCase | None, str | None]:
        current, etag = super().load_test_case_with_etag(test_case_id, scope_id)
        if current is not None:
            super().save_test_case(current)
        return current, etag


def test_a_name_fill_the_store_refuses_is_recorded_with_its_reason_and_logged_and_the_next_boot_fills_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage, store = memory_storage()
    _store_nameless(storage, "a")
    corpus = _own_corpus(_own("a"))
    key = f"{SUBJECT}/a"

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.definition_seed"):
        refused = _boot(_NameRefusingStorage(store), corpus)

    assert refused.name_fill_failed == {"template_case": {key: "the document store is read-only for maintenance"}}
    assert refused.total_name_fill_failed == 1 and not refused.named and not refused.name_fill_contended
    assert f"1 NAMELESS, NAMING REFUSED BY STORAGE ({key}: the document store is read-only" in refused.summary()
    assert any(
        r.levelno == logging.WARNING and key in r.getMessage() and "read-only for maintenance" in r.getMessage()
        for r in caplog.records
    ), "the refusal is logged at WARNING with the store's reason"
    assert _cases_on(storage, _subject(storage))[0].name is None, "the case stays nameless"

    assert _boot(storage, corpus).named == {"template_case": [key]}, "the next boot fills it"


def test_a_name_fill_lost_to_another_writer_is_recorded_as_contended_and_the_next_boot_fills_it() -> None:
    storage, store = memory_storage()
    _store_nameless(storage, "a")
    corpus = _own_corpus(_own("a"))
    key = f"{SUBJECT}/a"

    contended = _boot(_ContendedStorage(store), corpus)

    assert contended.name_fill_contended == {"template_case": [key]}
    assert contended.total_name_fill_contended == 1 and not contended.named and not contended.name_fill_failed
    assert f"1 nameless, naming lost to another writer, retried next boot ({key})" in contended.summary()
    assert _cases_on(storage, _subject(storage))[0].name is None, "the other writer's write is not undone"

    assert _boot(storage, corpus).named == {"template_case": [key]}, "the next boot fills it"


class _CountingStorage(EvalStorage):
    """A store that counts its test-case queries by template revision, as a store paying for each hydration would."""

    def __init__(self, store: InMemoryDocumentStore) -> None:
        super().__init__(store)
        self.queries: dict[str | None, int] = {}

    def query_test_cases(self, scope_id: str, *, template_id: str | None = None) -> list[EvalTestCase]:
        self.queries[template_id] = self.queries.get(template_id, 0) + 1
        return super().query_test_cases(scope_id, template_id=template_id)


def test_a_seed_reads_each_template_revision_s_cases_once_however_many_corpus_cases_it_has() -> None:
    storage, store = memory_storage()
    _boot(storage, _own_corpus(_own("a"), _own("b"), _own("c")))
    for case in _cases_on(storage, _subject(storage)):
        storage.save_test_case(case.model_copy(update={"name": None}))
    corpus = _own_corpus(_own("a"), _own("b"), _own("c"), _own("d"))
    counting = _CountingStorage(store)

    boot = _boot(counting, corpus)

    assert counting.queries.get(_subject(storage).id) == 1, "one read of the revision, not one per corpus case"
    assert boot.named == {"template_case": [f"{SUBJECT}/a", f"{SUBJECT}/b", f"{SUBJECT}/c"]}
    assert boot.needs_reset == {"template_case": [f"{SUBJECT}/d"]}, "the revision held cases when the boot began"
    assert [c.name for c in _cases_on(storage, _subject(storage))] == ["a", "b", "c"]


def test_two_corpus_cases_of_one_content_name_the_stored_nameless_case_once() -> None:
    storage, _ = memory_storage()
    _store_nameless(storage, "a", stratum="plain")
    twin = _own("twin", variation_params={"invoice": "INV-a"}, host_payload={"persona": "buyer a"}, stratum="boundary")
    corpus = _own_corpus(_own("a", stratum="plain"), twin)

    boot = _boot(storage, corpus)

    assert boot.named == {"template_case": [f"{SUBJECT}/a"]}, "the second corpus case finds no nameless case left"
    assert boot.needs_reset == {"template_case": [f"{SUBJECT}/twin"]}
    assert [c.name for c in _cases_on(storage, _subject(storage))] == ["a"]


def test_a_name_a_live_case_of_the_revision_carries_is_not_given_to_a_nameless_case() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a"), _own("b")))
    case_a, case_b = _cases_on(storage, _subject(storage))
    storage.save_test_case(case_b.model_copy(update={"name": "a"}))
    storage.save_test_case(case_a.model_copy(update={"name": None}))

    boot = _boot(storage, _own_corpus(_own("a"), _own("b")))

    assert not boot.named, "b's case carries the name a, and b's case is not nameless"
    assert [(c.id, c.name) for c in _cases_on(storage, _subject(storage))] == [(case_a.id, None), (case_b.id, "a")]


def test_a_name_only_an_archived_case_of_the_revision_carries_is_given_to_the_nameless_case() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a"), _own("b")))
    case_a, case_b = _cases_on(storage, _subject(storage))
    storage.save_test_case(case_b.model_copy(update={"name": "a", "archived": True}))
    storage.save_test_case(case_a.model_copy(update={"name": None}))

    boot = _boot(storage, _own_corpus(_own("a"), _own("b")))

    assert boot.named == {"template_case": [f"{SUBJECT}/a"]}, "an archived case's name is carried by no live case"
    assert {c.id: c.name for c in _cases_on(storage, _subject(storage))} == {case_a.id: "a", case_b.id: "a"}


def _two_nameless_of_one_content(storage: EvalStorage) -> tuple[EvalTestCase, EvalTestCase]:
    """Two stored live nameless cases of a's content under two ids, as two writers of one case's content can store."""
    first = _store_nameless(storage, "a")
    second = first.model_copy(update={"id": f"{first.id}-twin"})
    storage.save_test_case(second)
    return first, second


class _OtherWriterStorage(EvalStorage):
    """A store where another writer changes the first test case the seed reads with its token, just before it reads it."""

    def __init__(self, store: InMemoryDocumentStore, change: dict[str, Any]) -> None:
        super().__init__(store)
        self.change = change
        self.changed: str | None = None

    def load_test_case_with_etag(self, test_case_id: str, scope_id: str) -> tuple[EvalTestCase | None, str | None]:
        if self.changed is None:
            current, _ = super().load_test_case_with_etag(test_case_id, scope_id)
            assert current is not None
            super().save_test_case(current.model_copy(update=self.change))
            self.changed = test_case_id
        return super().load_test_case_with_etag(test_case_id, scope_id)


def test_a_name_another_writer_gave_a_case_after_the_seed_read_the_revision_is_not_given_twice() -> None:
    storage, store = memory_storage()
    _two_nameless_of_one_content(storage)
    writer = _OtherWriterStorage(store, {"name": "a"})

    boot = _boot(writer, _own_corpus(_own("a")))

    assert not boot.named and not boot.name_fill_contended and not boot.name_fill_failed
    names = {c.id: c.name for c in _cases_on(storage, _subject(storage))}
    assert writer.changed is not None
    assert names.pop(writer.changed) == "a"
    assert list(names.values()) == [None], "the other case of that content is not named a as well"


def test_a_case_another_writer_archived_after_the_seed_read_the_revision_is_not_named() -> None:
    storage, store = memory_storage()
    _two_nameless_of_one_content(storage)
    writer = _OtherWriterStorage(store, {"archived": True})

    boot = _boot(writer, _own_corpus(_own("a")))

    assert boot.named == {"template_case": [f"{SUBJECT}/a"]}, "the live case of that content is named instead"
    cases = {c.id: c for c in _cases_on(storage, _subject(storage))}
    archived = cases.pop(writer.changed or "")
    assert archived.archived and archived.name is None
    assert [c.name for c in cases.values()] == ["a"]


def _refusing_cases(*, refuse: str) -> Any:
    """A toy host whose check over a template case refuses the case named ``refuse``, with its own reason."""

    def check(case: Any) -> None:
        if case.name == refuse:
            persona = case.host_payload.get("persona")
            raise ValidationFailedError(f"label {persona!r} is not in the bank", remedy="fix it")

    return replace(
        toyhost_host(),
        template_checks=replace(TOYHOST_TEMPLATE_CHECKS, refuse_inadmissible_template_case=check),
    )


def test_a_template_case_the_hosts_check_refuses_is_written_by_none_of_the_seed_the_reset_and_the_rename() -> None:
    storage, _ = memory_storage()
    base = _refusing_cases(refuse="bad")
    host = replace(base, storage=storage)

    with pytest.raises(ValidationFailedError, match=r"bad: label 'buyer bad' is not in the bank"):
        seed_eval_definitions(host, _own_corpus(_own("good"), _own("bad")))
    assert storage.query_templates(TOYHOST_SCOPE) == [], "nothing was written"

    _boot(storage, _own_corpus(_own("good")))
    with pytest.raises(ValidationFailedError, match=r"bad: label 'buyer bad' is not in the bank|host refuses it"):
        reset_definitions(host, _own_corpus(_own("good"), _own("bad")), [TEMPLATE_KEY], overwrite_customized=True)
    assert [c.name for c in _cases_on(storage, _subject(storage))] == ["good"]

    (case,) = _cases_on(storage, _subject(storage))
    with pytest.raises(ValidationFailedError, match="is not in the bank"):
        case_rename(host, TOYHOST_SCOPE, case.id, "bad")
    assert _cases_on(storage, _subject(storage))[0].name == "good"


def test_a_template_case_with_a_blank_name_is_refused_at_authoring() -> None:
    with pytest.raises(ValueError, match="at least 1 character"):
        _own("   ")


# --- carrying live cases into the new revision ---------------------------------------------------------------------

#: What a carried copy re-homes; every other field is the source case's, unchanged.
_REHOMED = {"id", "template_id", "carried_from", "created_at"}

#: How many live cases people froze into the seeded battery, none of them the corpus's.
LIVE = 3

TEMPLATE_J = f"eval_template/{JUDGE_NAME}"


def _grown_with_its_set() -> SeedCorpus:
    """The full corpus grown by two judge cases the seeded battery never held, and its case set listing just them."""
    return _full_corpus(
        judge_cases=(_judge_case("a"), _judge_case("b"), _judge_case("c"), _judge_case("d")),
        case_sets=(SeedCaseSet(name="hard_negatives", template=JUDGE_NAME, judge_cases=("c", "d")),),
    )


def _with_live_cases(storage: EvalStorage) -> list[EvalTestCase]:
    """Freeze ``LIVE`` cases people wrote into the judge template's current revision; the corpus carries none."""
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert judge is not None
    people = [
        _judge_case(f"live-{i}", note=f"a person's verdict {i}", expected=1 + i % 2).authored(toyhost_judged_template())
        for i in range(LIVE)
    ]
    freeze_judge_cases(storage, template=judge, scope_id=TOYHOST_SCOPE, authored=people)
    live = [c for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=judge.id) if c.seed_name is None]
    assert len(live) == LIVE
    return live


def _grown_keys() -> list[str]:
    return [TEMPLATE_J, f"judge_case/{JUDGE_NAME}/c", f"judge_case/{JUDGE_NAME}/d", "case_set/hard_negatives"]


def test_a_battery_holding_live_cases_the_corpus_does_not_carry_is_refused_naming_carry_live_cases_first() -> None:
    storage, store = _seeded()
    live = _with_live_cases(storage)
    grown = _grown_with_its_set()
    keys = _drift(storage, grown).keys("stale")
    assert keys == _grown_keys(), _drift(storage, grown).render()
    before = copy.deepcopy(store.documents)

    with pytest.raises(ConflictError) as refused:
        _reset(storage, grown, keys)

    assert store.documents == before, "a refused reset writes nothing"
    said, remedy = str(refused.value), refused.value.remedy
    assert all(case.id in said for case in live), said
    assert "carry_live_cases" in said, "the refusal says the live cases are carried only on asking"
    assert "carry_live_cases=True" in remedy and "overwrite_customized=True" in remedy, remedy
    assert remedy.index("carry_live_cases=True") < remedy.index("overwrite_customized=True"), remedy
    assert "keeping" in remedy[: remedy.index("overwrite_customized=True")], "it says what the carry keeps"


def test_a_carry_reset_writes_the_corpus_battery_beside_a_copy_of_every_live_case_and_reads_current() -> None:
    storage, _ = _seeded()
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None
    live = _with_live_cases(storage)
    grown = _grown_with_its_set()

    reset = _reset(storage, grown, _drift(storage, grown).keys("stale"), carry_live_cases=True)

    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    old = storage.load_template(first.id, TOYHOST_SCOPE)
    assert old is not None and old.archived, "the superseded revision is archived as any reset archives it"
    battery = storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)
    assert sorted(c.seed_name for c in battery if c.seed_name) == ["a", "b", "c", "d"], "the corpus's cases, afresh"
    carried = {c.carried_from: c for c in battery if c.carried_from}
    assert set(carried) == {c.id for c in live} and len(battery) == 4 + LIVE
    for source in live:
        copied = carried[source.id]
        assert copied.id != source.id and copied.template_id == second.id
        assert copied.model_dump(exclude=_REHOMED) == source.model_dump(exclude=_REHOMED), "content and labels kept"
    kept = {c.id: c for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=first.id)}
    assert all(kept[c.id] == c for c in live), "the source cases stay on the archived revision, unedited"
    assert reset.carried == {source.id: carried[source.id].id for source in live}
    rendered = reset.render().splitlines()
    assert all(f"carried {source.id} -> {carried[source.id].id}" in rendered for source in live), reset.render()
    (entry,) = [e for e in reset.reset if e.key == TEMPLATE_J]
    assert entry.written == f"revision 2, carrying {LIVE} live case(s)", reset.render()
    assert f"{TEMPLATE_J}: stale -> revision 2, carrying {LIVE} live case(s)" in reset.render()
    latest = storage.query_case_sets(TOYHOST_SCOPE, name="hard_negatives")[0]
    by_name = {c.seed_name: c.id for c in battery if c.seed_name}
    assert latest.template_id == second.id and latest.test_case_ids == [by_name["c"], by_name["d"]]
    assert reset.stranded_case_sets == [], "the corpus's own set moved with its template"


def test_the_same_carry_reset_again_writes_nothing() -> None:
    storage, store = _seeded()
    _with_live_cases(storage)
    grown = _grown_with_its_set()
    keys = _drift(storage, grown).keys("stale")
    _reset(storage, grown, keys, carry_live_cases=True)
    before = copy.deepcopy(store.documents)

    again = _reset(storage, grown, keys, carry_live_cases=True)
    plain = _reset(storage, grown, keys)

    assert store.documents == before, "a reset of what reads current writes nothing, carried cases and all"
    for result in (again, plain):
        assert [(e.key, e.before, e.written_id) for e in result.reset] == [(k, "current", "") for k in keys]
        assert result.carried == {} and result.stranded_case_sets == []
        assert set(_states(result.after).values()) == {"current"}, result.after.render()


def test_a_customized_judge_template_is_refused_under_carry_alone_and_both_flags_write_over_it_and_carry() -> None:
    storage, store = _seeded()
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert judge is not None
    storage.save_template(judge.model_copy(update={"intent": "an operator's own wording"}))
    live = _with_live_cases(storage)
    grown = _grown_with_its_set()
    keys = _drift(storage, grown).keys("stale", "customized")
    assert _states(_drift(storage, grown))[TEMPLATE_J] == "customized"
    before = copy.deepcopy(store.documents)

    with pytest.raises(ConflictError) as refused:
        _reset(storage, grown, keys, carry_live_cases=True)

    assert store.documents == before
    assert f"{TEMPLATE_J}: it reads customized" in str(refused.value), str(refused.value)
    assert "overwrite_customized=True" in refused.value.remedy and "carry_live_cases=True" in refused.value.remedy
    reset = _reset(storage, grown, keys, carry_live_cases=True, overwrite_customized=True)
    (entry,) = [e for e in reset.reset if e.key == TEMPLATE_J]
    assert (entry.before, entry.discarded) == ("customized", True)
    assert set(reset.carried) == {c.id for c in live}
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


def test_a_case_set_outside_the_corpus_over_the_archived_revision_is_named_and_not_minted_again() -> None:
    storage, _ = _seeded()
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None
    live = _with_live_cases(storage)
    picks = mint_case_set(
        storage, scope_id=TOYHOST_SCOPE, name="people's picks", template_id=first.id, test_case_ids=[c.id for c in live]
    )
    grown = _grown_with_its_set()

    reset = _reset(storage, grown, _drift(storage, grown).keys("stale"), carry_live_cases=True)

    (line,) = reset.stranded_case_sets
    assert picks.ref.label in line and f"{JUDGE_NAME!r} revision 1" in line, line
    assert line in reset.render().splitlines()
    versions = storage.query_case_sets(TOYHOST_SCOPE, name="people's picks")
    assert [(v.version, v.template_id) for v in versions] == [(1, first.id)], "a set outside the corpus is not minted"


def test_under_carry_a_pulled_case_reading_unknown_beside_live_cases_is_still_refused() -> None:
    """With no record of what was seeded, a live case may be an older seeding of a corpus case: carrying it beside
    the corpus's would hold both. The host's digests answer it, or the operator's overwrite."""
    storage = _seeded_before_30()
    _with_live_cases(storage)
    assert _states(_drift(storage, _grown()))[GROWN_KEY] == "unknown"

    with pytest.raises(ConflictError, match=f"{GROWN_KEY}: it is written with its judge template and reads unknown"):
        _reset(storage, _grown(), [TEMPLATE_J], carry_live_cases=True)

    then = corpus_digests(toyhost_host(storage=storage), _full_corpus())
    reset = _reset(storage, _grown(), [TEMPLATE_J], carry_live_cases=True, seeded_digests=then)
    assert len(reset.carried) == LIVE and set(_states(reset.after).values()) == {"current"}


def test_the_first_remedy_for_live_cases_beside_an_unrecorded_case_names_the_host_s_digests_with_the_carry() -> None:
    """Followed as written, the remedy for a pre-.30 battery holding live cases is the carry that succeeds: it names
    the host's ``seeded_digests`` with it, since the carry alone meets the corpus case reading unknown. That second
    refusal names them too, ahead of the overwrite."""
    storage = _seeded_before_30()
    _with_live_cases(storage)

    with pytest.raises(ConflictError) as first:
        _reset(storage, _grown(), [TEMPLATE_J])
    with pytest.raises(ConflictError) as second:
        _reset(storage, _grown(), [TEMPLATE_J], carry_live_cases=True)

    for refused in (first.value, second.value):
        remedy = refused.remedy
        assert "seeded_digests=run.corpus_digests(host, " in remedy and GROWN_KEY in remedy, remedy
        assert remedy.index("seeded_digests") < remedy.index("overwrite_customized=True"), remedy
    assert first.value.remedy.startswith(
        f"run.reset_definitions(..., [{TEMPLATE_J!r}], carry_live_cases=True, seeded_digests="
    ), first.value.remedy
    then = corpus_digests(toyhost_host(storage=storage), _full_corpus())
    reset = _reset(storage, _grown(), [TEMPLATE_J], carry_live_cases=True, seeded_digests=then)
    assert len(reset.carried) == LIVE, "the call the first remedy names succeeds"


def test_live_cases_beside_a_customized_template_are_refused_naming_both_flags_then_the_overwrite_alone() -> None:
    """A battery refused both for live cases and for a definition that may be an operator's is answered by the two
    flags together, which keep every live case, and second by the overwrite alone, which leaves them archived."""
    storage, store = _seeded()
    judge = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert judge is not None
    storage.save_template(judge.model_copy(update={"intent": "an operator's own wording"}))
    live = _with_live_cases(storage)
    grown = _grown_with_its_set()
    keys = _drift(storage, grown).keys("stale", "customized")
    before = copy.deepcopy(store.documents)

    with pytest.raises(ConflictError) as refused:
        _reset(storage, grown, keys)

    assert store.documents == before
    said, remedy = str(refused.value), refused.value.remedy
    assert f"{TEMPLATE_J}: it reads customized" in said and all(case.id in said for case in live), said
    both = remedy.index("carry_live_cases=True, overwrite_customized=True)")
    alone = remedy.index("], overwrite_customized=True)")
    assert both < alone, remedy
    assert "leaves the live cases only on the archived revision" in remedy[alone:], remedy
    assert remedy.count(repr(TEMPLATE_J)) == 2, "each call names the template once, though two refusals name it"
    reset = _reset(storage, grown, keys, carry_live_cases=True, overwrite_customized=True)
    assert set(reset.carried) == {case.id for case in live}


class _CarryRefusingStorage(EvalStorage):
    """A store that refuses every carried copy after the first, as a store failing part-way through a carry does."""

    copies = 0

    def save_test_case(self, test_case: EvalTestCase, *, if_match: str | None = None) -> None:
        if test_case.carried_from is not None:
            if self.copies:
                raise StorageError("the document store went away")
            self.copies += 1
        super().save_test_case(test_case, if_match=if_match)


def test_a_carry_failing_part_way_names_each_live_case_left_only_on_the_archived_revision() -> None:
    """A retried reset reads the new revision, so it never finds the cases a failed carry left behind: the failure
    names them."""
    storage, store = _seeded()
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None
    live = _with_live_cases(storage)
    grown = _grown_with_its_set()

    with pytest.raises(StorageError) as failed:
        _reset(_CarryRefusingStorage(store), grown, _drift(storage, grown).keys("stale"), carry_live_cases=True)

    said = str(failed.value)
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    copied = {c.carried_from for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id) if c.carried_from}
    left = [case.id for case in live if case.id not in copied]
    assert len(left) == LIVE - 1, copied
    assert "the document store went away" in said and f"{JUDGE_NAME!r} revision 2 ({second.id})" in said, said
    assert f"{LIVE - 1} live case(s) not yet carried stay only on the archived revision" in said, said
    assert all(case_id in said for case_id in left) and not any(source in said for source in copied), said


def test_a_template_s_own_live_cases_are_carried_into_its_next_revision() -> None:
    storage, _ = memory_storage()
    _boot(storage, _own_corpus(_own("a")))
    first = _subject(storage)
    operators = EvalTestCase(
        scope_id=TOYHOST_SCOPE,
        template_id=first.id,
        variation_params={"invoice": "INV-ops"},
        host_payload={"persona": "an operator's buyer"},
        name="ops",
        stratum="lookalike",
    )
    storage.save_test_case(operators)
    grown = _own_corpus(_own("a"), _own("b"))

    with pytest.raises(ConflictError, match="carry_live_cases"):
        _reset(storage, grown, [_own_key("b")])
    reset = _reset(storage, grown, [_own_key("b")], carry_live_cases=True)

    second = _subject(storage)
    cases = _cases_on(storage, second)
    assert [(c.name, c.seed_name, c.carried_from) for c in cases] == [
        ("a", "a", None),
        ("b", "b", None),
        ("ops", None, operators.id),
    ]
    assert cases[2].model_dump(exclude=_REHOMED) == operators.model_dump(exclude=_REHOMED)
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


def _rated_by(rater: str) -> CalibrationRating:
    """A person's rating in the toy scope that carries what was rated, so a freeze from labels can make a case of it."""
    document = {**stored_sample(CalibrationRating), "scope_id": TOYHOST_SCOPE, "rater": rater}
    del document["id"]
    return CalibrationRating.from_dict(document)


def test_a_freeze_of_the_same_labels_after_a_carry_names_the_copy_and_a_later_carry_copies_it_once() -> None:
    storage, _ = _seeded()
    for rater in ("ana@example.com", "bo@example.com"):
        storage.save_calibration_rating(_rated_by(rater))
    first = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert first is not None
    (rated,) = freeze_judge_cases(storage, template=first, scope_id=TOYHOST_SCOPE, from_labels=True).cases
    grown = _grown_with_its_set()
    reset = _reset(storage, grown, _drift(storage, grown).keys("stale"), carry_live_cases=True)
    second = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert second is not None and second.revision == 2
    copy_id = reset.carried[rated.test_case_id]
    battery = {c.id for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)}

    (again,) = freeze_judge_cases(storage, template=second, scope_id=TOYHOST_SCOPE, from_labels=True).cases

    assert (again.test_case_id, again.created) == (copy_id, False), "the copy is the case those labels freeze to"
    assert {c.id for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=second.id)} == battery
    regrown = _full_corpus(
        judge_cases=tuple(_judge_case(name) for name in "abcde"),
        case_sets=(SeedCaseSet(name="hard_negatives", template=JUDGE_NAME, judge_cases=("c", "d")),),
    )
    later = _reset(storage, regrown, _drift(storage, regrown).keys("stale"), carry_live_cases=True)
    third = storage.load_template_by_name(JUDGE_NAME, TOYHOST_SCOPE)
    assert third is not None and third.revision == 3
    copies = [c for c in storage.query_test_cases(TOYHOST_SCOPE, template_id=third.id) if c.carried_from]
    assert sorted(c.carried_from or "" for c in copies) == sorted(later.carried), later.render()
    assert copy_id in later.carried and len(copies) == 1, "the labelled case is carried once, not twice"
    assert set(_states(later.after).values()) == {"current"}, later.after.render()


def test_a_corpus_case_s_unrecorded_predecessor_is_written_over_under_both_flags_and_never_carried() -> None:
    """A case the host's own seed stored under a corpus case's name, recording no seed, is that case's old copy: the
    overwrite replaces it, and the carry, which keeps what the corpus does not carry, leaves it on the old revision."""
    storage = _host_seeded_before_32()
    first = _subject(storage)
    old_b = _named(storage, first, "b")
    operators = EvalTestCase(
        scope_id=TOYHOST_SCOPE,
        template_id=first.id,
        variation_params={"invoice": "INV-ops"},
        host_payload={"persona": "an operator's buyer"},
        name="ops",
    )
    storage.save_test_case(operators)
    now = _own_corpus(_own("a"), _own("b"))
    reading = next(r for r in _drift(storage, now).readings if r.key == _own_key("b"))
    assert (reading.state, reading.stored_id) == ("unknown", old_b.id), reading.line

    for flags in ({}, {"carry_live_cases": True}):
        with pytest.raises(ConflictError, match=re.escape(f"{_own_key('b')}: it is written with its template")) as no:
            _reset(storage, now, [TEMPLATE_KEY], **flags)
        assert "judge template" not in str(no.value), "a template case's template is no judge template"
    reset = _reset(storage, now, [TEMPLATE_KEY], carry_live_cases=True, overwrite_customized=True)

    cases = _cases_on(storage, _subject(storage))
    assert [(c.name, c.seed_name, c.carried_from) for c in cases] == [
        ("a", "a", None),
        ("b", "b", None),
        ("ops", None, operators.id),
    ], "the corpus's b once, no copy of its predecessor, and the operator's own case carried"
    assert reset.carried == {operators.id: cases[2].id}
    assert set(_states(reset.after).values()) == {"current"}, reset.after.render()


async def test_the_reset_action_carries_live_cases_on_asking() -> None:
    def seeded_with_live_cases() -> EvalStorage:
        storage, _ = _seeded()
        _with_live_cases(storage)
        return storage

    storage = off_loop(seeded_with_live_cases)
    grown = _grown_with_its_set()
    (tool,) = eval_catalogue(definition_drift_actions(lambda scope_id: grown)).mount_all(standard_tools())[:1]
    host, caller = OpsHost.reading(toyhost_host(storage=storage)), Caller(scope_id=TOYHOST_SCOPE, identity="operator")
    asked = {"action": "definitions_reset", "definitions": _grown_keys()}

    refused = await tool.call(asked, host=host, caller=caller)
    carried = await tool.call({**asked, "carry_live_cases": True}, host=host, caller=caller)

    assert refused.is_error and "carry_live_cases" in refused.text, refused.text
    assert not carried.is_error and f"carrying {LIVE} live case(s)" in carried.text, carried.text
    assert carried.text.splitlines()[-1] == "drift: 0 stale, 0 customized, 0 unknown, 0 absent, 9 current"


# =============================================================================
# A template the reset leaves current is given the corpus's presentation names it lacks, never one it holds
# =============================================================================


def _named_in_the_corpus() -> EvalTemplate:
    """The toy template as a corpus that later named its goal check and two strata declares it."""
    return _template().model_copy(
        update={
            "goal_check_names": {EVERY_FIELD_EMITTED: "All fields emitted"},
            "stratum_names": {"lookalike": "Corpus lookalikes", "plain": "Plain invoices"},
        }
    )


def _seeded_bare_then_named_by_an_operator() -> tuple[EvalStorage, InMemoryDocumentStore, EvalTemplate]:
    """The toy template seeded with no names, then given one stratum's name as an operator's ``update_template``
    would: a corpus naming it later still reads current, since no digest reads the names."""
    storage, store = memory_storage()
    _seed(storage, _corpus(_template()))
    (stored,) = storage.query_templates(TOYHOST_SCOPE)
    storage.save_template(stored.model_copy(update={"stratum_names": {"lookalike": "Operator's lookalikes"}}))
    (stored,) = storage.query_templates(TOYHOST_SCOPE)
    return storage, store, stored


def test_a_template_the_reset_leaves_current_is_given_the_names_it_lacks_and_a_second_reset_writes_nothing() -> None:
    storage, store, before = _seeded_bare_then_named_by_an_operator()
    named = _corpus(_named_in_the_corpus())
    assert _states(_drift(storage, named)) == {TEMPLATE_KEY: "current"}

    reset = _reset(storage, named, [TEMPLATE_KEY])

    (after,) = storage.query_templates(TOYHOST_SCOPE)
    assert after.goal_check_names == {EVERY_FIELD_EMITTED: "All fields emitted"}
    assert after.stratum_names == {"lookalike": "Operator's lookalikes", "plain": "Plain invoices"}, (
        "an entry the store holds is never overwritten"
    )
    assert after.model_dump(exclude={"goal_check_names", "stratum_names"}) == before.model_dump(
        exclude={"goal_check_names", "stratum_names"}
    ), "only the two presentation fields are written: same id, revision, seed record and updated_at"
    assert [(entry.key, entry.written_id) for entry in reset.reset] == [(TEMPLATE_KEY, "")], "left as it is"
    assert reset.presentation_named == {
        "eval_template": {after.name: [f"goal check {EVERY_FIELD_EMITTED}", "stratum plain"]}
    }
    assert reset.presentation_fill_failed == {}
    assert (
        f"{TEMPLATE_KEY}: given presentation names from the corpus (goal check {EVERY_FIELD_EMITTED}, stratum plain)"
        in reset.render().splitlines()
    ), reset.render()
    assert set(_states(reset.after).values()) == {"current"}

    written = copy.deepcopy(store.documents)
    again = _reset(storage, named, [TEMPLATE_KEY])
    assert store.documents == written, "a second reset writes nothing"
    assert (again.presentation_named, again.presentation_fill_failed) == ({}, {})
    assert "presentation" not in again.render()


def test_a_name_the_reset_cannot_give_is_reported_with_its_reason_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    storage, _, stored = _seeded_bare_then_named_by_an_operator()
    clashing = _template().model_copy(update={"stratum_names": {"plain": "Operator's lookalikes"}})
    skip = 'stratum plain: name "Operator\'s lookalikes" already on stratum lookalike'

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.definition_seed"):
        reset = _reset(storage, _corpus(clashing), [TEMPLATE_KEY])

    assert reset.presentation_skipped == {"eval_template": {stored.name: [skip]}} and reset.presentation_named == {}
    assert f"{TEMPLATE_KEY}: PRESENTATION NAMES SKIPPED ({skip})" in reset.render().splitlines(), reset.render()
    assert any("eval.reset_definitions" in r.getMessage() and skip in r.getMessage() for r in caplog.records)


def test_a_template_the_reset_was_not_named_is_filled_when_it_reads_current_after() -> None:
    storage, _, _ = _seeded_bare_then_named_by_an_operator()

    reset = _reset(storage, _corpus(_named_in_the_corpus()), [])

    assert reset.reset == []
    assert set(reset.presentation_named["eval_template"]) == {toyhost_template().name}


def test_a_template_the_reset_writes_carries_the_corpus_names_and_is_not_filled_again() -> None:
    storage, _, _ = _seeded_bare_then_named_by_an_operator()
    moved = _corpus(_named_in_the_corpus().model_copy(update={"description": "now five cases"}))

    reset = _reset(storage, moved, [TEMPLATE_KEY])

    written = storage.load_template_by_name(toyhost_template().name, TOYHOST_SCOPE)
    assert written is not None and written.revision == 2
    assert written.stratum_names == {"lookalike": "Corpus lookalikes", "plain": "Plain invoices"}
    assert reset.presentation_named == {}, "the new revision was written with the corpus's names"


class _TemplateRefusingStorage(EvalStorage):
    """A store down for template writes."""

    def save_template(self, template: EvalTemplate) -> None:
        raise StorageError("the document store is read-only for maintenance")


def test_a_presentation_fill_the_store_refuses_is_reported_with_its_reason_and_the_next_reset_fills_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage, store, _ = _seeded_bare_then_named_by_an_operator()
    named = _corpus(_named_in_the_corpus())
    name = toyhost_template().name

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.definition_seed"):
        refused = _reset(_TemplateRefusingStorage(store), named, [TEMPLATE_KEY])

    assert refused.presentation_fill_failed == {
        "eval_template": {name: "the document store is read-only for maintenance"}
    }
    assert refused.presentation_named == {}
    assert (
        f"{TEMPLATE_KEY}: PRESENTATION NAMES REFUSED BY STORAGE (the document store is read-only for maintenance)"
        in refused.render().splitlines()
    ), refused.render()
    assert any(
        r.levelno == logging.WARNING and "eval.reset_definitions" in r.getMessage() and name in r.getMessage()
        for r in caplog.records
    )
    (stored,) = storage.query_templates(TOYHOST_SCOPE)
    assert stored.stratum_names == {"lookalike": "Operator's lookalikes"}, "nothing was written"

    assert set(_reset(storage, named, [TEMPLATE_KEY]).presentation_named["eval_template"]) == {name}
