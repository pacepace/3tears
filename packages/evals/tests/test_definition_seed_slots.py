"""What the definition seed writes, what it reads as occupied, and what it refuses — never what it skips in silence.

Pinned here:

- **A judge config's slot is ``(rubric_dim_id, name)``.** A dim carrying two configs — the active one a
  run inherits and an archived one a launch names by id (an A/B's control arm) — seeds both; a second
  pass writes neither, and an archived occupant is not resurrected.
- **A corpus that cannot be seeded as written is refused when it is built**: two documents of one type
  under one natural key, and two non-archived judge configs for one dim. Each refusal sits beside the
  shape that constructs.
- **A seeded rubric dim an operator retired stays retired**, archived or deleted: a delete leaves a
  tombstone for the key, the seed does not write it back, and the outcome names it.
- **A config the store would contradict is withheld and named**: a non-archived corpus config for a dim
  the store already holds an active config for is not written (it would supersede the operator's for
  every run), and the outcome and its summary say which.
- **Every template meets the gates ``create_template`` applies, before anything is written** — the world
  gate, the goal checks' discrimination proof, and each host check — and is stored as admission resolves
  it. The whole corpus is admitted, so a template whose slot is occupied is refused too.

Mutations that turn this file red (each applied to a saved copy and restored from it): the judge-config
slot keyed by ``rubric_dim_id`` alone; each of the four ``SeedCorpus`` defect lines removed; the
``conflicts=`` argument dropped from the judge-config pass; the ``admit_template`` call replaced by the
corpus template as given; and ``admit_template`` with its ``refuse_unsupplied_world`` or
``refuse_non_discriminating_checks`` line removed. (Measured: 7, 1, 1, 1, 1, 1, 5, 2 and 1 tests red.)
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from typing import Any

import pytest

from threetears.evals.kernel import EvalStorage, StorageError, ValidationFailedError
from threetears.evals.kernel.host import TemplateChecks
from threetears.evals.schema import EvalTemplate
from threetears.evals.run import (
    SeedCorpus,
    SeedOutcome,
    create_rubric_dim,
    delete_judge_config,
    delete_rubric_dim,
    seed_eval_definitions,
    update_rubric_dim,
)
from packages.evals.tests.factories import make_judge_config, make_rubric_dim, memory_storage
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.run import EVERY_FIELD_EMITTED, toyhost_template

SCOPE = toyhost_template().scope_id
DIM = "play.pacing"


def _admit(_definition: object) -> None:
    """A host check with nothing to refuse, so the rule under test is the engine's."""


def _seed(
    storage: EvalStorage,
    *,
    templates: Sequence[EvalTemplate] = (),
    corpus: SeedCorpus | None = None,
    refuse_undeliverable: Callable[[EvalTemplate], None] = _admit,
) -> SeedOutcome:
    checks = TemplateChecks(
        require_known_tools_allowed=_admit,
        refuse_undeclared_world_seed=_admit,
        refuse_undeliverable_template=refuse_undeliverable,
        kinds={},
        refuse_inadmissible_template_case=_admit,
    )
    return seed_eval_definitions(
        toyhost_host(storage=storage, template_checks=checks),
        corpus if corpus is not None else SeedCorpus(scope_id=SCOPE, templates=tuple(templates)),
    )


# =============================================================================
# Judge configs: two for one dim, both seeded
# =============================================================================


def _two_pacing_judges() -> SeedCorpus:
    return SeedCorpus(
        scope_id=SCOPE,
        judge_configs=(
            make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing-strict"),
            make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing-lenient", archived=True),
        ),
    )


def test_two_judge_configs_for_one_dim_both_seed_and_a_second_pass_writes_neither() -> None:
    storage, _ = memory_storage()

    first = _seed(storage, corpus=_two_pacing_judges())
    again = _seed(storage, corpus=_two_pacing_judges())

    assert first.created["judge_config"] == 2
    assert first.created_keys["judge_config"] == [f"{DIM}/pacing-strict", f"{DIM}/pacing-lenient"]
    assert (again.created["judge_config"], again.skipped["judge_config"]) == (0, 2)
    stored = {(c.name, c.archived) for c in storage.query_judge_configs(SCOPE)}
    assert stored == {("pacing-strict", False), ("pacing-lenient", True)}
    active = storage.load_active_judge_config(DIM, SCOPE)
    assert active is not None and active.name == "pacing-strict"


def test_a_config_the_operator_archived_is_not_resurrected() -> None:
    storage, _ = memory_storage()
    _seed(storage, corpus=_two_pacing_judges())
    for config in storage.query_judge_configs(SCOPE):
        storage.save_judge_config(config.model_copy(update={"archived": True}))

    again = _seed(storage, corpus=_two_pacing_judges())

    assert (again.created["judge_config"], again.skipped["judge_config"]) == (0, 2)
    assert storage.load_active_judge_config(DIM, SCOPE) is None


def test_a_seeded_judge_config_the_operator_deleted_stays_deleted_and_is_named() -> None:
    """#620's tombstone, carried to judge configs: a delete is a decision the next boot must not undo."""
    storage, _ = memory_storage()
    _seed(storage, corpus=_two_pacing_judges())
    strict = next(c for c in storage.query_judge_configs(SCOPE) if c.name == "pacing-strict")

    delete_judge_config(storage, strict.id, SCOPE, confirm=strict.id)
    again = _seed(storage, corpus=_two_pacing_judges())

    assert {c.name for c in storage.query_judge_configs(SCOPE)} == {"pacing-lenient"}, "written back"
    assert again.created["judge_config"] == 0
    assert again.deleted == {"judge_config": [f"{DIM}/pacing-strict"]}
    (tombstone,) = storage.query_judge_config_tombstones(SCOPE)
    assert (tombstone.rubric_dim_id, tombstone.name, tombstone.deleted_config_id) == (DIM, "pacing-strict", strict.id)


def test_a_refused_judge_config_delete_writes_no_tombstone() -> None:
    storage, _ = memory_storage()
    _seed(storage, corpus=_two_pacing_judges())
    strict = next(c for c in storage.query_judge_configs(SCOPE) if c.name == "pacing-strict")

    with pytest.raises(ValidationFailedError):
        delete_judge_config(storage, strict.id, SCOPE, confirm="not-the-id")

    assert storage.query_judge_config_tombstones(SCOPE) == []


# =============================================================================
# Rubric dims: archived or deleted, a seeded dim stays retired
# =============================================================================


def _one_seeded_dim() -> SeedCorpus:
    return SeedCorpus(scope_id=SCOPE, rubric_dims=(make_rubric_dim(scope_id=SCOPE, key="play.pacing"),))


def test_a_seeded_rubric_dim_the_operator_archived_is_not_resurrected() -> None:
    storage, _ = memory_storage()
    _seed(storage, corpus=_one_seeded_dim())
    (seeded,) = storage.query_rubric_dims(SCOPE)
    update_rubric_dim(storage, seeded.id, SCOPE, {"archived": True})

    again = _seed(storage, corpus=_one_seeded_dim())

    assert (again.created["rubric_dim"], again.skipped["rubric_dim"]) == (0, 1)
    assert storage.load_active_rubric_dim("play.pacing", SCOPE) is None


def test_a_seeded_rubric_dim_the_operator_deleted_stays_deleted_and_is_named() -> None:
    """A delete is a decision, like an archive: the seed must not undo it at the next boot."""
    storage, _ = memory_storage()
    _seed(storage, corpus=_one_seeded_dim())
    (seeded,) = storage.query_rubric_dims(SCOPE)

    delete_rubric_dim(storage, seeded.id, SCOPE, confirm=seeded.id)
    again = _seed(storage, corpus=_one_seeded_dim())

    assert storage.query_rubric_dims(SCOPE) == [], "the deleted dim was written back"
    assert again.created["rubric_dim"] == 0
    assert again.deleted == {"rubric_dim": ["play.pacing"]}
    assert "1 not written, deleted by an operator (play.pacing)" in again.summary()
    assert not again.nothing_to_do, "a withheld deleted key is something the seed did"
    (tombstone,) = storage.query_rubric_dim_tombstones(SCOPE)
    assert (tombstone.key, tombstone.deleted_dim_id) == ("play.pacing", seeded.id)


def test_a_deleted_key_authored_again_by_hand_is_the_operators_and_the_seed_leaves_it() -> None:
    """The tombstone retires the key from the SEED only: authoring it again is the way back."""
    storage, _ = memory_storage()
    _seed(storage, corpus=_one_seeded_dim())
    (seeded,) = storage.query_rubric_dims(SCOPE)
    delete_rubric_dim(storage, seeded.id, SCOPE, confirm=seeded.id)

    authored = create_rubric_dim(storage, {"key": "play.pacing", "dim": seeded.dim.model_dump()}, scope_id=SCOPE)
    again = _seed(storage, corpus=_one_seeded_dim())

    assert storage.query_rubric_dims(SCOPE) == [authored]
    assert (again.created["rubric_dim"], again.skipped["rubric_dim"]) == (0, 1)


def test_a_refused_delete_writes_no_tombstone() -> None:
    storage, _ = memory_storage()
    _seed(storage, corpus=_one_seeded_dim())
    (seeded,) = storage.query_rubric_dims(SCOPE)

    with pytest.raises(ValidationFailedError):
        delete_rubric_dim(storage, seeded.id, SCOPE, confirm="not-the-id")

    assert storage.query_rubric_dim_tombstones(SCOPE) == []
    assert storage.query_rubric_dims(SCOPE) == [seeded]


# =============================================================================
# A corpus that cannot be seeded as written is refused at construction
# =============================================================================


@pytest.mark.parametrize(
    ("corpus_fields", "said"),
    [
        (
            lambda: {"templates": (toyhost_template(), toyhost_template().model_copy(update={"id": "other"}))},
            "two templates named 'Invoice field extraction'",
        ),
        (
            lambda: {"rubric_dims": (make_rubric_dim(scope_id=SCOPE), make_rubric_dim(scope_id=SCOPE))},
            "two rubric dims keyed 'conversation.tone'",
        ),
        (
            lambda: {
                "judge_configs": (
                    make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing", archived=True),
                    make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing", archived=True),
                )
            },
            f"two judge configs named 'pacing' for rubric dim '{DIM}'",
        ),
        (
            lambda: {
                "judge_configs": (
                    make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing-strict"),
                    make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing-lenient"),
                )
            },
            f"more than one non-archived judge config for rubric dim '{DIM}'",
        ),
    ],
    ids=["template name", "rubric dim key", "judge config identity", "two active configs for one dim"],
)
def test_a_corpus_that_cannot_be_seeded_as_written_is_refused(
    corpus_fields: Callable[[], dict[str, Any]], said: str
) -> None:
    with pytest.raises(ValueError, match=said):
        SeedCorpus(scope_id=SCOPE, **corpus_fields())


def test_the_shapes_beside_those_refusals_construct() -> None:
    """One name on two dims, and one active config beside archived ones on one dim, are distinct slots."""
    corpus = SeedCorpus(
        scope_id=SCOPE,
        judge_configs=(
            make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="v1"),
            make_judge_config(scope_id=SCOPE, rubric_dim_id="play.tension", name="v1"),
            make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="v0", archived=True),
            make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="v-1", archived=True),
        ),
    )

    assert len(corpus.judge_configs) == 4


# =============================================================================
# A config the store would contradict is withheld and named
# =============================================================================


def test_an_active_corpus_config_for_a_dim_the_operator_configured_is_withheld_and_named() -> None:
    storage, _ = memory_storage()
    storage.save_judge_config(make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="operators-own"))

    outcome = _seed(storage, corpus=_two_pacing_judges())

    assert outcome.conflicted == {"judge_config": [f"{DIM}/pacing-strict"]}
    assert outcome.created_keys["judge_config"] == [f"{DIM}/pacing-lenient"], "an archived config contradicts nothing"
    assert f"1 NOT WRITTEN, CONFLICTING WITH THE STORE ({DIM}/pacing-strict)" in outcome.summary()
    active = storage.load_active_judge_config(DIM, SCOPE)
    assert active is not None and active.name == "operators-own"


def test_once_the_operators_config_is_archived_the_corpus_config_seeds() -> None:
    """The positive control on the same store: the conflict was the live config, nothing else."""
    storage, _ = memory_storage()
    storage.save_judge_config(make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="operators-own", archived=True))

    outcome = _seed(storage, corpus=_two_pacing_judges())

    assert outcome.conflicted == {}
    assert outcome.created["judge_config"] == 2


# =============================================================================
# Templates meet every gate create_template applies, before anything is written
# =============================================================================


def test_a_template_authoring_admits_is_seeded_in_the_shape_admission_resolves() -> None:
    storage, _ = memory_storage()

    outcome = _seed(storage, templates=[toyhost_template()])

    assert outcome.created["eval_template"] == 1
    (stored,) = storage.query_templates(SCOPE)
    assert toyhost_template().kind_spec == {}, "the corpus states no spec, so a filled one came from admission"
    assert stored.kind_spec["graded_fields"] == ["invoice_number", "invoice_date", "total_amount", "vendor_name"]


def _refused(
    storage: EvalStorage, template: EvalTemplate, refuse_undeliverable: Callable[[EvalTemplate], None] = _admit
) -> str:
    """Seed a corpus of ``template`` beside a judge config; assert nothing at all was written; return why."""
    corpus = SeedCorpus(
        scope_id=SCOPE,
        templates=(template,),
        judge_configs=(make_judge_config(scope_id=SCOPE, rubric_dim_id=DIM, name="pacing"),),
    )
    with pytest.raises(ValidationFailedError) as refused:
        _seed(storage, corpus=corpus, refuse_undeliverable=refuse_undeliverable)
    assert storage.query_judge_configs(SCOPE) == [], "a refused corpus writes nothing, not the rest of it"
    return refused.value.message


def test_a_template_naming_world_state_the_host_cannot_supply_refuses_the_seed() -> None:
    storage, _ = memory_storage()
    typo = toyhost_template().model_copy(update={"goal_state_checks": ['fired("payment_hlod")']})

    said = _refused(storage, typo)

    assert "names no dimension this host's world declares" in said and repr(typo.name) in said
    assert storage.query_templates(SCOPE) == []


def test_a_goal_check_without_a_control_refuses_the_seed() -> None:
    storage, _ = memory_storage()
    unproven = toyhost_template().model_copy(update={"goal_check_controls": None})

    said = _refused(storage, unproven)

    assert "Unproven: 'call_count(\"extractor.emit_field\") == 4'" in said
    assert storage.query_templates(SCOPE) == []


def test_a_host_check_refusing_a_template_refuses_the_seed() -> None:
    storage, _ = memory_storage()

    def undeliverable(template: EvalTemplate) -> None:
        raise ValidationFailedError(
            f"kind {template.candidate_kind!r} cannot honour this", remedy="author it for a kind that can"
        )

    said = _refused(storage, toyhost_template(), refuse_undeliverable=undeliverable)

    assert "cannot honour this" in said
    assert storage.query_templates(SCOPE) == []


def test_a_template_whose_slot_is_occupied_is_still_admitted() -> None:
    """The verdict is the corpus's and the host's, not the store's: a host's CI over an empty store
    reaches the answer its boot over a seeded one would."""
    storage, _ = memory_storage()
    typo = toyhost_template().model_copy(update={"goal_state_checks": ['fired("payment_hlod")']})
    storage.save_template(typo)

    with pytest.raises(ValidationFailedError, match="names no dimension this host's world declares"):
        _seed(storage, templates=[typo])


# =============================================================================
# A stored template is given the corpus's presentation names it lacks, never one it holds
# =============================================================================


def _named_in_the_corpus(**stratum_names: str) -> EvalTemplate:
    """The toy template as a corpus that later named its goal check and two strata declares it."""
    return toyhost_template().model_copy(
        update={
            "goal_check_names": {EVERY_FIELD_EMITTED: "All fields emitted"},
            "stratum_names": stratum_names or {"lookalike": "Corpus lookalikes", "plain": "Plain invoices"},
        }
    )


def _stored_with(storage: EvalStorage, **names: Any) -> EvalTemplate:
    """Seed the toy template bare, then give it ``names`` as an operator's ``update_template`` would."""
    _seed(storage, templates=[toyhost_template()])
    (stored,) = storage.query_templates(SCOPE)
    if names:
        storage.save_template(stored.model_copy(update=names))
    (stored,) = storage.query_templates(SCOPE)
    return stored


def test_a_stored_template_is_given_the_presentation_names_it_lacks_and_keeps_every_one_it_holds() -> None:
    storage, store = memory_storage()
    before = _stored_with(storage, stratum_names={"lookalike": "Operator's lookalikes"})

    outcome = _seed(storage, templates=[_named_in_the_corpus()])

    (after,) = storage.query_templates(SCOPE)
    assert after.goal_check_names == {EVERY_FIELD_EMITTED: "All fields emitted"}
    assert after.stratum_names == {"lookalike": "Operator's lookalikes", "plain": "Plain invoices"}, "never overwritten"
    assert (after.id, after.updated_at, after.seed_digest) == (before.id, before.updated_at, before.seed_digest)
    assert after.model_dump(exclude={"goal_check_names", "stratum_names"}) == before.model_dump(
        exclude={"goal_check_names", "stratum_names"}
    ), "only the two presentation fields are written"
    assert outcome.presentation_named == {
        "eval_template": {after.name: [f"goal check {EVERY_FIELD_EMITTED}", "stratum plain"]}
    }
    assert outcome.skipped["eval_template"] == 1 and "1 given presentation names from the corpus" in outcome.summary()

    written = copy.deepcopy(store.documents)
    again = _seed(storage, templates=[_named_in_the_corpus()])
    assert store.documents == written, "a second pass writes nothing"
    assert again.presentation_named == {} and "presentation" not in again.summary()


def test_a_name_the_stored_template_gives_another_entry_or_a_check_it_lacks_is_not_given_and_is_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage, store = memory_storage()
    _stored_with(storage, stratum_names={"other": "Plain invoices"}, goal_state_checks=[], goal_check_controls=None)
    held = _named_in_the_corpus(plain="Plain invoices")
    before = copy.deepcopy(store.documents)

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.definition_seed"):
        outcome = _seed(storage, templates=[held])

    (after,) = storage.query_templates(SCOPE)
    assert (after.goal_check_names, after.stratum_names) == ({}, {"other": "Plain invoices"})
    assert outcome.presentation_named == {} and store.documents == before
    skips = [
        f"goal check {EVERY_FIELD_EMITTED}: not held by the stored template",
        "stratum plain: name 'Plain invoices' already on stratum other",
    ]
    assert outcome.presentation_skipped == {"eval_template": {after.name: skips}}
    assert f"1 PRESENTATION NAMES SKIPPED ({after.name}: {', '.join(skips)})" in outcome.summary()
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and "eval.seed" in r.getMessage()]
    assert [skip for skip in skips if any(skip in line for line in warned)] == skips, warned
    assert _seed(storage, templates=[held]).presentation_skipped == outcome.presentation_skipped, "on every boot"


def test_a_skip_is_reported_beside_the_names_given_and_an_entry_already_named_is_no_skip() -> None:
    storage, _ = memory_storage()
    stored = _stored_with(
        storage,
        goal_check_names={EVERY_FIELD_EMITTED: "Operator's name"},
        stratum_names={"lookalike": "Plain invoices"},
    )

    outcome = _seed(
        storage, templates=[_named_in_the_corpus(lookalike="Lookalikes", plain="Plain invoices", rush="Rush")]
    )

    assert outcome.presentation_named == {"eval_template": {stored.name: ["stratum rush"]}}
    assert outcome.presentation_skipped == {
        "eval_template": {stored.name: ["stratum plain: name 'Plain invoices' already on stratum lookalike"]}
    }, "the check and the stratum that hold a name keep it, unreported"


def test_a_template_the_pass_creates_carries_the_corpus_names_and_is_not_filled_again() -> None:
    storage, _ = memory_storage()

    outcome = _seed(storage, templates=[_named_in_the_corpus()])

    (stored,) = storage.query_templates(SCOPE)
    assert stored.stratum_names == {"lookalike": "Corpus lookalikes", "plain": "Plain invoices"}
    assert outcome.created["eval_template"] == 1 and outcome.presentation_named == {}


class _TemplateRefusingStorage(EvalStorage):
    """A store down for template writes."""

    def save_template(self, template: EvalTemplate) -> None:
        raise StorageError("the document store is read-only for maintenance")


def test_a_presentation_fill_the_store_refuses_is_recorded_with_its_reason_and_the_next_boot_fills_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage, store = memory_storage()
    _stored_with(storage)

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.definition_seed"):
        refused = _seed(_TemplateRefusingStorage(store), templates=[_named_in_the_corpus()])

    name = toyhost_template().name
    assert refused.presentation_fill_failed == {
        "eval_template": {name: "the document store is read-only for maintenance"}
    }
    assert refused.presentation_named == {} and "1 PRESENTATION NAMES REFUSED BY STORAGE" in refused.summary()
    assert any(r.levelno == logging.WARNING and name in r.getMessage() for r in caplog.records)
    (stored,) = storage.query_templates(SCOPE)
    assert stored.stratum_names == {}, "nothing was written"

    assert set(_seed(storage, templates=[_named_in_the_corpus()]).presentation_named["eval_template"]) == {name}
