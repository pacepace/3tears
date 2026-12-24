"""A template a run was launched from keeps what it measures: ``update_template`` refuses to edit it in place.

A run names its template by id, and a re-judge, a run summary and a comparison read the stored template for what the
run was asked. So once a run names a template, an update of any field its measured digest covers is refused, naming
the two ways to write new content (a definitions reset, a new template), and nothing is stored. Everything else stays
editable in place on any template: its name and description, its archive flag, how a page prints it, and the judge a
rubric dimension declares. A template no run has used is edited as freely as it ever was.

The fields are enumerated off the model, so a field a later build adds fails here until it is given a case.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from threetears.evals.kernel import JUDGE_KIND, ConflictError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.template_content import RECORD_FIELDS, UNMEASURED_TEMPLATE_FIELDS
from threetears.evals.run import update_template
from threetears.evals.schema import EvalTemplate, RubricDim
from threetears.evals.schema.models import ClaimCriterion, PageBudget, RepairBudget

from packages.evals.tests.factories import make_eval_run, memory_storage
from packages.evals.tests.fixtures.toyhost.corpus import TOYHOST_SCOPE
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.judge import toyhost_judged_template
from packages.evals.tests.fixtures.toyhost.run import EVERY_FIELD_EMITTED

RUN_ID = "run-of-the-template"


def _dim(name: str, **changes: Any) -> dict[str, Any]:
    fields = {"name": name, "description": "Every field is read.", "scale": "pass_fail", "judge": "builtin", **changes}
    return RubricDim(**fields).model_dump(mode="json")


def _stored_template() -> EvalTemplate:
    """The toy template with a rubric dimension, a unit dimension, a claim criterion and a second goal check, so every
    field below has something to be edited from or named by."""
    template = toyhost_judged_template()
    return EvalTemplate.model_validate(
        {
            **template.model_dump(mode="json"),
            "unit_rubric": [_dim("extraction.unit_read")],
            "claim_criteria": [
                ClaimCriterion(
                    name="extraction.facts",
                    pages=PageBudget(per_document_chars=8000, total_chars=24000, window_chars=1200),
                    repairs=RepairBudget(max_items_per_cell=10),
                    judge="builtin",
                ).model_dump(mode="json")
            ],
            "preconditions": [
                {"expression": "state.page_reader.scan_quality == 'faint'", "presumes": "the scan is hard to read"}
            ],
        }
    )


#: One edit per field a run measures.
MEASURED_EDITS: dict[str, dict[str, Any]] = {
    "intent": {"intent": "Extract only the totals."},
    "candidate_kind": {"candidate_kind": JUDGE_KIND},
    "tools_required": {"tools_required": ["ledger"]},
    "universal": {"universal": True},
    "tools_allowed": {"tools_allowed": ["ledger"]},
    "variation_axes": {"variation_axes": [{"name": "language", "generator": "enum", "values": ["de", "fr"]}]},
    "conversation": {
        "conversation": {"actors": [{"id": "buyer", "policy": "Brief.", "intent": "Get the invoice read."}]}
    },
    "world_seed": {"world_seed": {"namespaces": {}}},
    "kind_spec": {"kind_spec": {"graded_fields": ["total_amount"]}},
    "preconditions": {"preconditions": []},
    "goal_state_checks": {"goal_state_checks": [], "goal_check_controls": None},
    "goal_check_controls": {"goal_check_controls": None},
    "rubric": {"rubric": [_dim("extraction.layout")]},
    "claim_criteria": {"claim_criteria": []},
    "unit_rubric": {"unit_rubric": []},
}

#: One edit per field no run measures.
EXEMPT_EDITS: dict[str, dict[str, Any]] = {
    "name": {"name": "Invoice fields, renamed"},
    "description": {"description": "Reworded for the catalogue."},
    "archived": {"archived": True},
    "goal_check_names": {"goal_check_names": {EVERY_FIELD_EMITTED: "Every field"}},
    "stratum_names": {"stratum_names": {"plain": "Plain invoices"}},
    "claim_unit_names": {"claim_unit_names": {"extraction.facts": "field"}},
}


def test_every_template_field_is_edited_below() -> None:
    fields = set(EvalTemplate.model_fields)
    assert set(MEASURED_EDITS) == fields - UNMEASURED_TEMPLATE_FIELDS
    assert set(EXEMPT_EDITS) == (fields & UNMEASURED_TEMPLATE_FIELDS) - RECORD_FIELDS


def _host_with_a_run(template: EvalTemplate, **run_fields: Any) -> EvalHost:
    """The toy host holding ``template`` and one run of it."""
    host = toyhost_host()
    host.storage.save_template(template)
    fields = {"id": RUN_ID, "scope_id": TOYHOST_SCOPE, "template_id": template.id, "status": "completed", **run_fields}
    host.storage.save_eval_run(make_eval_run(**fields))
    return host


@pytest.mark.parametrize("field", sorted(MEASURED_EDITS))
def test_a_measured_field_of_a_template_a_run_used_is_refused_and_nothing_is_stored(field: str) -> None:
    template = _stored_template()
    host = _host_with_a_run(template)
    before = host.storage.load_template(template.id, TOYHOST_SCOPE)

    with pytest.raises(ConflictError) as refused:
        update_template(host, template.id, TOYHOST_SCOPE, MEASURED_EDITS[field])

    assert field in refused.value.message and RUN_ID in refused.value.message, refused.value.message
    assert "reset_definitions" in refused.value.remedy and "create_template" in refused.value.remedy
    assert host.storage.load_template(template.id, TOYHOST_SCOPE) == before


@pytest.mark.parametrize("field", sorted(EXEMPT_EDITS))
def test_a_field_no_run_measures_is_edited_in_place_whatever_runs_the_template_has(field: str) -> None:
    template = _stored_template()
    host = _host_with_a_run(template)

    edited = update_template(host, template.id, TOYHOST_SCOPE, EXEMPT_EDITS[field])

    assert getattr(edited, field) == EXEMPT_EDITS[field][field]
    assert host.storage.load_template(template.id, TOYHOST_SCOPE) == edited


@pytest.mark.parametrize("rubric", ["rubric", "unit_rubric"])
def test_a_rubric_edit_that_only_declares_its_judge_is_made_in_place_and_one_that_also_rewords_is_not(
    rubric: str,
) -> None:
    """A dimension stored before judges were declared is launched only once its template declares one, so the
    declaration lands on the stored template; words moved beside it are an edit like any other."""
    dim = _dim("extraction.layout", judge=None)
    template = EvalTemplate.model_validate({**toyhost_judged_template().model_dump(mode="json"), rubric: [dim]})
    host = _host_with_a_run(template)

    with pytest.raises(ConflictError, match=rf"what its runs measured \({rubric}\)"):
        reworded = {**dim, "judge": "builtin", "description": "Every field is read twice."}
        update_template(host, template.id, TOYHOST_SCOPE, {rubric: [reworded]})
    declared = update_template(host, template.id, TOYHOST_SCOPE, {rubric: [{**dim, "judge": "builtin"}]})

    (stored,) = getattr(declared, rubric)
    assert (stored.judge, stored.description) == ("builtin", dim["description"])


def test_a_template_no_run_used_is_edited_and_stamped() -> None:
    template = _stored_template()
    host = _host_with_a_run(template, template_id="another-template")

    edited = update_template(host, template.id, TOYHOST_SCOPE, MEASURED_EDITS["intent"])

    assert edited.intent == "Extract only the totals." and edited.updated_at > template.updated_at


def test_a_template_no_run_used_is_edited_without_reading_the_runs_of_any_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope's run history, each run with its host's payload, was paged on every edit of an unused template."""
    storage, store = memory_storage()
    template = _stored_template()
    storage.save_template(template)
    for index in range(5):
        storage.save_eval_run(
            make_eval_run(id=f"run-{index}", scope_id=TOYHOST_SCOPE, template_id="another-template", status="completed")
        )
    runs_shipped: list[int] = []
    read = store.by_doc_type

    def counted(doc_type: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = read(doc_type, *args, **kwargs)
        if doc_type == "eval_run":
            runs_shipped.append(len(rows))
        return rows

    monkeypatch.setattr(store, "by_doc_type", counted)
    edited = update_template(toyhost_host(storage=storage), template.id, TOYHOST_SCOPE, MEASURED_EDITS["intent"])

    assert edited.intent == "Extract only the totals."
    assert runs_shipped == [0]


def test_an_archived_run_still_holds_its_template_and_writing_a_field_back_as_it_was_changes_nothing() -> None:
    template = _stored_template()
    host = _host_with_a_run(template, archived=True)

    with pytest.raises(ConflictError):
        update_template(host, template.id, TOYHOST_SCOPE, MEASURED_EDITS["intent"])
    echoed = update_template(host, template.id, TOYHOST_SCOPE, {"intent": template.intent, "description": "Echoed."})

    assert (echoed.intent, echoed.description) == (template.intent, "Echoed.")


def test_a_run_this_build_cannot_read_holds_no_edit_back_and_is_said_to_have_been_passed_over(
    caplog: pytest.LogCaptureFixture,
) -> None:
    storage, store = memory_storage()
    template = _stored_template()
    storage.save_template(template)
    run = make_eval_run(id=RUN_ID, scope_id=TOYHOST_SCOPE, template_id=template.id, status="completed")
    store.upsert({**run.to_dict(), "k_runs": "not a count"})

    with caplog.at_level(logging.WARNING, logger="threetears.evals.run.authoring"):
        edited = update_template(toyhost_host(storage=storage), template.id, TOYHOST_SCOPE, MEASURED_EDITS["intent"])

    assert edited.intent == "Extract only the totals."
    assert any("1 run(s) it cannot read" in record.getMessage() for record in caplog.records)
