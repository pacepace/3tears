"""The toy host's judged variant, end to end: its kind renders the evidence, the engine's judge scores it.

The toy host ships as reference code for a host adopting the engine, and its judged variant
(``fixtures/toyhost/judge.py``) is the shape a document subject takes: a kind that renders what its
judge reads, and a judge that scores only what it was shown. Its scripted judge grades the output
against the case material it finds in the prompt, so every score below is a function of the
evidence the kind rendered and the engine placed — a kind that stopped rendering, or an engine that
stopped forwarding, changes the scores rather than passing.
"""

from __future__ import annotations

from dataclasses import replace

from threetears.evals.analysis import summarize_run
from threetears.evals.ops.label_queue import label_queue_list, label_queue_rate
from threetears.evals.schema.models import JudgedArtifact
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.judge import (
    FAITHFULNESS_DIM,
    FIELD_READ_DIM,
    TOY_JUDGE_MODEL,
    TOY_JUDGE_PRICE_SOURCE,
    ScriptedJudgeClient,
    toyhost_judge_service,
    toyhost_judged_template,
    toyhost_unit_judged_template,
)
from packages.evals.tests.fixtures.toyhost.kind import (
    INVOICE_FIELDS,
    READER_HEADING,
    TOY_DOCUMENTS,
    TOY_SCRIPTS,
    render_invoice,
)
from packages.evals.tests.fixtures.toyhost.run import execute_toyhost_run
from packages.evals.tests.off_loop import off_loop


async def test_every_judged_toy_cell_is_scored_on_what_its_kind_rendered_and_keeps_that_evidence() -> None:
    client = ScriptedJudgeClient()
    path = await execute_toyhost_run(
        host=toyhost_host(),
        template=toyhost_judged_template(),
        judge_service=toyhost_judge_service(client),
        judge_model=TOY_JUDGE_MODEL,
    )

    results = await path.results()
    assert results, "the judged drive produced no cells"
    misses = {(script.model, doc): len(fields) for script in TOY_SCRIPTS for doc, fields in script.misses.items()}
    for result in results:
        assert result.judge_error is None and not result.judge_cannot_tell
        assert result.transcript_score is None and result.outcome_score is None, "a document has no conversation axes"
        (score,) = result.rubric_scores
        trace = await path.trace(result)
        assert trace is not None and trace.judged_artifact is JudgedArtifact.DOCUMENT
        assert trace.judge_evidence is not None
        document_id = trace.trace[0]["document_id"]
        document = next(doc for doc in TOY_DOCUMENTS if doc.document_id == document_id)
        assert trace.judge_evidence.case_material == render_invoice(document)
        # Scored from what the judge was shown: the share of fields the extraction reproduced.
        matched = len(INVOICE_FIELDS) - misses[result.model, document_id]
        assert (score.dim, score.score) == (FAITHFULNESS_DIM, 1 + round(4 * matched / len(INVOICE_FIELDS)))
        # The judge's dollars are qualified by the source its client reported, and by nothing the
        # engine supplied: the engine names no provider of its own.
        (judge_row,) = [row for row in result.usage if row.role == "judge"]
        assert judge_row.cost_usd is not None and judge_row.price_source == TOY_JUDGE_PRICE_SOURCE
    assert len(client.calls) == len(results), "one rubric call per cell, and no conversation axis"


async def test_each_field_is_judged_on_what_the_reader_returned_and_a_person_can_check_it() -> None:
    """The unit-judged variant, end to end: the kind cuts its output and hands the reader's returns as its one unit
    material, the judge passes a field only where those say it was read, the run's summary reads the rate, and a person
    labels a field from the queue, shown what the judge was shown."""
    client = ScriptedJudgeClient()
    host = replace(toyhost_host(), attests_person=lambda *, scope_id, caller, person, operation: person)
    template = toyhost_unit_judged_template()
    off_loop(host.storage.save_template, template)
    path = await execute_toyhost_run(
        host=host,
        template=template,
        judge_service=toyhost_judge_service(client),
        judge_model=TOY_JUDGE_MODEL,
    )

    results = await path.results()
    misses = {(script.model, doc): fields for script in TOY_SCRIPTS for doc, fields in script.misses.items()}
    for result in results:
        trace = await path.trace(result)
        assert trace is not None and trace.claim_evidence is not None
        document_id = trace.trace[0]["document_id"]
        verdicts = {
            INVOICE_FIELDS[unit.unit]: unit.score.score
            for unit in result.unit_scores[FIELD_READ_DIM].units
            if unit.score is not None
        }
        missed = misses[result.model, document_id]
        assert verdicts == {name: int(name not in missed) for name in INVOICE_FIELDS}, "graded from the unit material"
        assert trace.claim_evidence.unit_material is not None
        assert trace.claim_evidence.unit_material.startswith(READER_HEADING)
    rubric_calls = [user for system, user in client.calls if FIELD_READ_DIM not in system]
    assert len(rubric_calls) == len(results) and not any(READER_HEADING in user for user in rubric_calls)
    assert len(client.calls) == len(results) * (1 + len(INVOICE_FIELDS))

    # The drive runs each model as a run of its own; the summary and the queue are read over the first.
    run_id, scope_id = results[0].eval_run_id, results[0].scope_id
    n_cells = sum(result.eval_run_id == run_id for result in results)
    summary = off_loop(summarize_run, host, run_id, scope_id)
    (dimension,) = summary.unit_dimensions
    assert (dimension.name, dimension.n, dimension.n_units) == (FIELD_READ_DIM, n_cells, 4 * n_cells)
    queue = off_loop(lambda: label_queue_list(host, scope_id, run_ids=[run_id], criteria=[FIELD_READ_DIM]))
    item = queue.items[0]
    assert READER_HEADING in item.case_material and item.outputs[0].text.startswith("[field=")
    off_loop(
        lambda: label_queue_rate(
            host,
            scope_id,
            collected_by="page",
            person="ana",
            run_ids=[run_id],
            handle=item.handle,
            verdicts={f"A/{FIELD_READ_DIM}": "pass"},
        )
    )
    (rating,) = off_loop(host.storage.query_unit_ratings, scope_id)
    assert (rating.rubric_dim, rating.rater, rating.score) == (FIELD_READ_DIM, "ana", 1)
